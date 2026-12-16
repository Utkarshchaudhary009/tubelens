(() => {
  const voiceListEl = document.getElementById("voice-list");
  const voiceSelectEl = document.getElementById("voice-select");
  const voicePreviewBtn = document.getElementById("voice-preview-btn");
  const voiceCountEl = document.getElementById("voice-count");
  const voiceSearchEl = document.getElementById("voice-search");
  const voiceLangEl = document.getElementById("voice-lang");
  const bookQueryEl = document.getElementById("book-query");
  const bookLoadBtn = document.getElementById("book-load-btn");
  const bookFileInput = document.getElementById("book-file-input");
  const bookUploadBtn = document.getElementById("book-upload-btn");
  const scriptTextEl = document.getElementById("script-text");
  const prepareBtn = document.getElementById("prepare-btn");
  const playBtn = document.getElementById("play-btn");
  const stopBtn = document.getElementById("stop-btn");
  const speedInput = document.getElementById("speed-input");
  const activeVoicePill = document.getElementById("active-voice-pill");
  const statusText = document.getElementById("status-text");
  const positionText = document.getElementById("position-text");
  const scriptView = document.getElementById("script-view");

  let allVoices = [];
  let activeVoice = "af_heart";
  let currentScript = null;
  let currentSentence = 0;
  let currentWord = 0;
  let playing = false;
  let ws = null;
  let audioCtx = null;
  let activeSources = [];
  let scheduledChunks = [];
  let nextScheduleTime = 0;
  let decodeChain = Promise.resolve();
  let pendingMeta = null;
  let highlightTimer = null;
  let streamEpoch = 0;
  let httpSessionId = 0;

  function ensureAudioCtx() {
    if (!audioCtx) {
      audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    }
    if (audioCtx.state === "suspended") {
      audioCtx.resume();
    }
  }

  function extractError(data, status) {
    return data?.error?.message || data?.detail || `HTTP ${status}`;
  }

  function populateVoiceDropdown() {
    if (!voiceSelectEl) return;
    voiceSelectEl.innerHTML = "";
    const groups = new Map();
    for (const v of allVoices) {
      const label = v.language_name || v.language;
      if (!groups.has(label)) groups.set(label, []);
      groups.get(label).push(v);
    }
    for (const [langLabel, items] of groups.entries()) {
      const og = document.createElement("optgroup");
      og.label = `${langLabel} (${items.length})`;
      for (const v of items) {
        const opt = document.createElement("option");
        opt.value = v.id;
        opt.textContent = `${v.name} (${v.id}) · ${v.gender}`;
        og.appendChild(opt);
      }
      voiceSelectEl.appendChild(og);
    }
    voiceSelectEl.value = activeVoice;
  }

  function renderVoices() {
    const q = (voiceSearchEl.value || "").trim().toLowerCase();
    const lang = voiceLangEl.value;
    const filtered = allVoices.filter((v) => {
      if (lang && v.language !== lang) return false;
      if (q && !(`${v.id} ${v.name} ${v.language_name} ${v.accent}`.toLowerCase().includes(q))) return false;
      return true;
    });
    voiceCountEl.textContent = String(filtered.length);
    voiceListEl.innerHTML = "";
    for (const v of filtered) {
      const row = document.createElement("div");
      row.className = "voice-item" + (v.id === activeVoice ? " active" : "");
      row.innerHTML = `
        <div>
          <strong>${v.name}</strong> <span class="voice-meta">(${v.id})</span>
          <div class="voice-meta">${v.language_name} · ${v.gender}${v.engine && v.engine !== "kokoro-onnx" ? ` · ${v.engine}` : ""}</div>
        </div>
        <button class="btn" type="button" style="padding:4px 9px;font-size:12px;">Preview</button>
      `;
      row.addEventListener("click", (ev) => {
        if (ev.target.tagName === "BUTTON") {
          ev.stopPropagation();
          auditionVoice(v.id);
          return;
        }
        selectVoice(v.id);
      });
      voiceListEl.appendChild(row);
    }
  }

  async function auditionVoice(voiceId) {
    statusText.textContent = `Auditioning ${voiceId}...`;
    try {
      const url = `/api/v1/tts/voices/${encodeURIComponent(voiceId)}/preview`;
      const res = await fetch(url);
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(extractError(err, res.status));
      }
      const blob = await res.blob();
      const objUrl = URL.createObjectURL(blob);
      const audio = new Audio(objUrl);
      audio.onended = () => URL.revokeObjectURL(objUrl);
      await audio.play();
      statusText.textContent = `Playing preview for ${voiceId}`;
    } catch (err) {
      statusText.textContent = `Preview failed: ${err.message || err}`;
    }
  }

  function selectVoice(voiceId) {
    activeVoice = voiceId;
    activeVoicePill.textContent = voiceId;
    if (voiceSelectEl && voiceSelectEl.value !== voiceId) {
      voiceSelectEl.value = voiceId;
    }
    renderVoices();
    if (!playing || !currentScript) return;

    statusText.textContent = `Switching mid-sentence at S${currentSentence} W${currentWord} -> ${voiceId}...`;
    clearPlaybackQueue(false);
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({
        type: "switch_voice",
        script_id: currentScript.script_id,
        sentence_index: currentSentence,
        word_index: currentWord,
        voice: activeVoice,
        speed: Number(speedInput.value) || 1.0,
        format: "wav",
      }));
    } else {
      streamViaHttp(currentSentence, currentWord, true);
    }
  }

  function renderScript() {
    if (!currentScript) {
      scriptView.innerHTML = "";
      return;
    }
    scriptView.innerHTML = "";
    for (const s of currentScript.sentences) {
      const div = document.createElement("div");
      div.className = "sent" + (s.index === currentSentence ? " active" : "");
      div.dataset.sentence = String(s.index);
      for (const w of s.words) {
        const span = document.createElement("span");
        span.className = "word" + (s.index === currentSentence && w.index === currentWord ? " active" : "");
        span.textContent = w.text + " ";
        span.dataset.word = String(w.index);
        span.addEventListener("click", () => {
          currentSentence = s.index;
          currentWord = w.index;
          highlightPosition();
          if (playing) {
            startStream(s.index, w.index);
          }
        });
        div.appendChild(span);
      }
      scriptView.appendChild(div);
    }
  }

  function highlightPosition() {
    positionText.textContent = `Sentence ${currentSentence} · Word ${currentWord}`;
    for (const sentEl of scriptView.querySelectorAll(".sent")) {
      const sIdx = Number(sentEl.dataset.sentence);
      sentEl.classList.toggle("active", sIdx === currentSentence);
      for (const wEl of sentEl.querySelectorAll(".word")) {
        const wIdx = Number(wEl.dataset.word);
        wEl.classList.toggle("active", sIdx === currentSentence && wIdx === currentWord);
      }
    }
  }

  async function prepareScript() {
    const text = (scriptTextEl.value || "").trim();
    if (!text) return null;
    statusText.textContent = "Segmenting script into chapters, sentences, and word spans...";
    try {
      const res = await fetch("/api/v1/tts/scripts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, title: "Studio Passage" }),
      });
      const data = await res.json();
      if (!res.ok) {
        statusText.textContent = `Error: ${extractError(data, res.status)}`;
        return null;
      }
      currentScript = data;
      currentSentence = 0;
      currentWord = 0;
      renderScript();
      statusText.textContent = `Prepared ${data.sentences.length} sentences (${data.total_characters} chars).`;
      return data;
    } catch (err) {
      statusText.textContent = `Failed to prepare script: ${err.message || err}`;
      return null;
    }
  }

  async function ingestWorkId(workId, titleHint = "") {
    statusText.textContent = `Ingesting "${titleHint || workId}"...`;
    try {
      const sRes = await fetch("/api/v1/tts/scripts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ work_id: workId }),
      });
      const script = await sRes.json();
      if (!sRes.ok) {
        statusText.textContent = `Book ingest failed: ${extractError(script, sRes.status)}`;
        return;
      }
      currentScript = script;
      currentSentence = 0;
      currentWord = 0;
      scriptTextEl.value = script.sentences.slice(0, 12).map((s) => s.text).join(" ");
      renderScript();
      statusText.textContent = `Loaded "${script.title}": ${script.sentences.length} sentences.`;
    } catch (err) {
      statusText.textContent = `Book ingest failed: ${err.message || err}`;
    }
  }

  async function loadBookFromSearch() {
    const q = (bookQueryEl.value || "").trim();
    if (!q) return;
    statusText.textContent = `Searching pybookapi for "${q}"...`;
    try {
      const res = await fetch(`/api/v1/search?q=${encodeURIComponent(q)}&kinds=book&limit=10`);
      const data = await res.json();
      if (!res.ok) {
        statusText.textContent = `Search failed: ${extractError(data, res.status)}`;
        return;
      }
      const match = (data.results || []).find((w) =>
        (w.assets || []).some((a) => ["txt", "html", "htm", "xhtml", "epub", "pdf"].includes((a.format || "").toLowerCase()))
      );
      if (!match) {
        statusText.textContent = "No book with txt/html/epub/pdf asset found for that query.";
        return;
      }
      await ingestWorkId(match.id, match.title);
    } catch (err) {
      statusText.textContent = `Search error: ${err.message || err}`;
    }
  }

  async function uploadBookFile(file) {
    if (!file) return;
    statusText.textContent = `Extracting "${file.name}"...`;
    try {
      const res = await fetch(`/api/v1/tts/scripts/upload?filename=${encodeURIComponent(file.name)}`, {
        method: "POST",
        body: file,
      });
      const script = await res.json();
      if (!res.ok) {
        statusText.textContent = `Upload failed: ${extractError(script, res.status)}`;
        return;
      }
      currentScript = script;
      currentSentence = 0;
      currentWord = 0;
      scriptTextEl.value = script.sentences.slice(0, 12).map((s) => s.text).join(" ");
      renderScript();
      statusText.textContent = `Extracted "${script.title}": ${script.chapters.length} chapters, ${script.sentences.length} sentences.`;
    } catch (err) {
      statusText.textContent = `Upload failed: ${err.message || err}`;
    }
  }

  function clearPlaybackQueue(stopWs = true) {
    httpSessionId += 1;
    streamEpoch += 1;
    scheduledChunks = [];
    nextScheduleTime = 0;
    if (highlightTimer) {
      cancelAnimationFrame(highlightTimer);
      highlightTimer = null;
    }
    for (const src of activeSources) {
      try { src.stop(); } catch (_) {}
    }
    activeSources = [];
    if (stopWs && ws) {
      try { ws.close(); } catch (_) {}
      ws = null;
    }
  }

  function startHighlightLoop(epoch) {
    if (highlightTimer) return;
    const tick = () => {
      if (!playing || epoch !== streamEpoch || !audioCtx) {
        highlightTimer = null;
        return;
      }
      const now = audioCtx.currentTime;
      while (scheduledChunks.length > 1 && now > scheduledChunks[0].endTime) {
        scheduledChunks.shift();
      }
      const chunk = scheduledChunks[0];
      if (chunk && now >= chunk.startTime) {
        const elapsedMs = (now - chunk.startTime) * 1000;
        let nextSent = chunk.meta.sentence_index;
        let nextWord = currentWord;
        for (const t of chunk.timings) {
          if (elapsedMs >= t.start_ms && elapsedMs <= t.end_ms) {
            nextWord = t.index;
            break;
          }
          if (elapsedMs > t.end_ms) {
            nextWord = t.index;
          }
        }
        if (nextSent !== currentSentence || nextWord !== currentWord) {
          currentSentence = nextSent;
          currentWord = nextWord;
          highlightPosition();
        }
        statusText.textContent = `Streaming S${chunk.meta.sentence_index} in ${chunk.meta.voice} (${chunk.meta.lang})`;
      }
      highlightTimer = requestAnimationFrame(tick);
    };
    highlightTimer = requestAnimationFrame(tick);
  }

  function enqueueAudioChunk(meta, bytes) {
    const epoch = streamEpoch;
    decodeChain = decodeChain.then(async () => {
      if (!playing || epoch !== streamEpoch) return;
      ensureAudioCtx();
      const audioBuf = await audioCtx.decodeAudioData(bytes.slice(0));
      if (!playing || epoch !== streamEpoch) return;
      const src = audioCtx.createBufferSource();
      const gain = audioCtx.createGain();
      src.buffer = audioBuf;
      src.connect(gain);
      gain.connect(audioCtx.destination);
      const startTime = Math.max(audioCtx.currentTime + 0.015, nextScheduleTime || 0);
      const pauseSec = Math.max(0.04, (meta.pause_after_ms ?? 160) / 1000);
      nextScheduleTime = startTime + audioBuf.duration + pauseSec;
      if (meta.switched) {
        gain.gain.setValueAtTime(0.05, startTime);
        gain.gain.linearRampToValueAtTime(1.0, startTime + 0.05);
      }
      activeSources.push(src);
      src.onended = () => {
        activeSources = activeSources.filter((s) => s !== src);
      };
      const timings = meta.timings || [];
      scheduledChunks.push({
        meta,
        timings,
        startTime,
        endTime: startTime + audioBuf.duration,
      });
      src.start(startTime);
      startHighlightLoop(epoch);
    }).catch((err) => {
      if (playing && epoch === streamEpoch) {
        statusText.textContent = `Audio decode error: ${err.message || err}`;
      }
    });
  }

  async function streamViaHttp(fromSentence = 0, fromWord = 0, switched = false) {
    if (!currentScript) return;
    const mySession = ++httpSessionId;
    const speed = Number(speedInput.value) || 1.0;
    const voice = activeVoice;
    for (let idx = fromSentence; idx < currentScript.sentences.length; idx++) {
      if (!playing || mySession !== httpSessionId) return;
      const fw = idx === fromSentence ? fromWord : 0;
      const q = `voice=${encodeURIComponent(voice)}&speed=${encodeURIComponent(speed)}&from_word=${fw}`;
      const [audioRes, timRes] = await Promise.all([
        fetch(`/api/v1/tts/scripts/${currentScript.script_id}/sentences/${idx}/audio?${q}&format=wav`),
        fetch(`/api/v1/tts/scripts/${currentScript.script_id}/sentences/${idx}/timings?${q}`),
      ]);
      if (!playing || mySession !== httpSessionId) return;
      if (!audioRes.ok) {
        const err = await audioRes.json().catch(() => ({}));
        statusText.textContent = `Audio HTTP error: ${extractError(err, audioRes.status)}`;
        return;
      }
      const bytes = await audioRes.arrayBuffer();
      const timJson = timRes.ok ? await timRes.json() : { timings: [], lang: "en-us", duration_ms: 0 };
      enqueueAudioChunk(
        {
          sentence_index: idx,
          from_word: fw,
          voice,
          lang: timJson.lang || "en-us",
          duration_ms: timJson.duration_ms || 0,
          pause_after_ms: timJson.pause_after_ms ?? 160,
          switched: switched && idx === fromSentence,
          timings: timJson.timings || [],
        },
        bytes
      );
    }
  }

  async function startStream(fromSentence = 0, fromWord = 0) {
    if (!currentScript) {
      await prepareScript();
      if (!currentScript) return;
    }
    clearPlaybackQueue(true);
    ensureAudioCtx();
    playing = true;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    let opened = false;
    try {
      ws = new WebSocket(`${proto}//${window.location.host}/api/v1/tts/live`);
      ws.binaryType = "arraybuffer";
    } catch (_) {
      streamViaHttp(fromSentence, fromWord, false);
      return;
    }
    ws.onopen = () => {
      opened = true;
      ws.send(JSON.stringify({
        type: "start",
        script_id: currentScript.script_id,
        sentence_index: fromSentence,
        word_index: fromWord,
        voice: activeVoice,
        speed: Number(speedInput.value) || 1.0,
        format: "wav",
      }));
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        const msg = JSON.parse(ev.data);
        if (msg.type === "chunk_meta") {
          pendingMeta = msg;
        } else if (msg.type === "error") {
          statusText.textContent = `TTS error: ${msg.message || msg.code}`;
        } else if (msg.type === "done") {
          statusText.textContent = "Stream complete.";
        }
      } else if (ev.data instanceof ArrayBuffer && pendingMeta) {
        enqueueAudioChunk(pendingMeta, ev.data);
        pendingMeta = null;
      }
    };
    ws.onerror = () => {
      if (!opened && playing) {
        statusText.textContent = "WebSocket unavailable, falling back to HTTP segment streaming...";
        ws = null;
        streamViaHttp(fromSentence, fromWord, false);
      } else {
        statusText.textContent = "WebSocket error during streaming.";
      }
    };
  }

  prepareBtn.addEventListener("click", prepareScript);
  bookLoadBtn.addEventListener("click", loadBookFromSearch);
  if (bookUploadBtn && bookFileInput) {
    bookUploadBtn.addEventListener("click", () => bookFileInput.click());
    bookFileInput.addEventListener("change", () => {
      if (bookFileInput.files && bookFileInput.files[0]) {
        uploadBookFile(bookFileInput.files[0]);
        bookFileInput.value = "";
      }
    });
  }
  playBtn.addEventListener("click", () => startStream(currentSentence, currentWord));
  stopBtn.addEventListener("click", () => {
    playing = false;
    clearPlaybackQueue(true);
    statusText.textContent = "Stopped.";
  });
  voiceSearchEl.addEventListener("input", renderVoices);
  voiceLangEl.addEventListener("change", renderVoices);
  if (voiceSelectEl) {
    voiceSelectEl.addEventListener("change", () => {
      if (voiceSelectEl.value) selectVoice(voiceSelectEl.value);
    });
  }
  if (voicePreviewBtn) {
    voicePreviewBtn.addEventListener("click", () => {
      const vid = (voiceSelectEl && voiceSelectEl.value) || activeVoice;
      auditionVoice(vid);
    });
  }

  fetch("/api/v1/tts/voices")
    .then(async (r) => {
      const data = await r.json();
      if (!r.ok || !Array.isArray(data)) {
        throw new Error(extractError(data, r.status));
      }
      allVoices = data;
      voiceCountEl.textContent = String(allVoices.length);
      populateVoiceDropdown();
      renderVoices();
    })
    .catch((err) => {
      voiceCountEl.textContent = "0";
      statusText.textContent = `Could not load voice catalog: ${err.message || err}`;
    });

  const params = new URLSearchParams(window.location.search);
  const initialWork = params.get("work_id");
  if (initialWork) {
    ingestWorkId(initialWork);
  }
})();
