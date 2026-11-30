"use strict";

const saved = {
  get server() { return localStorage.getItem("jarvis.server") || ""; },
  set server(value) { value ? localStorage.setItem("jarvis.server", value) : localStorage.removeItem("jarvis.server"); },
  get token() { return localStorage.getItem("jarvis.token") || ""; },
  set token(value) { value ? localStorage.setItem("jarvis.token", value) : localStorage.removeItem("jarvis.token"); },
  get speak() { return localStorage.getItem("jarvis.speak") !== "0"; },
  set speak(value) { localStorage.setItem("jarvis.speak", value ? "1" : "0"); },
  get mode() { return localStorage.getItem("jarvis.mode") || "auto"; },
  set mode(value) { localStorage.setItem("jarvis.mode", value); },
  get localModel() { return localStorage.getItem("jarvis.localModel") === "1.7" ? "1.7" : "0.6"; },
  set localModel(value) { localStorage.setItem("jarvis.localModel", value); },
};

// Capacitor 原生插件（离线 ASR/TTS/大模型）；浏览器里没有就退回纯在线模式。
const Native = (window.Capacitor && window.Capacitor.Plugins && window.Capacitor.Plugins.JarvisNative) || null;
const usbServer = "http://127.0.0.1:18765";

const el = {
  status: document.getElementById("status"),
  dot: document.getElementById("dot"),
  conversation: document.getElementById("conversation"),
  mic: document.getElementById("mic-button"),
  stop: document.getElementById("stop-button"),
  form: document.getElementById("text-form"),
  input: document.getElementById("text-input"),
  settings: document.getElementById("settings"),
  settingsButton: document.getElementById("settings-button"),
  server: document.getElementById("server-input"),
  pair: document.getElementById("pair-input"),
  speak: document.getElementById("speak-input"),
  pairButton: document.getElementById("pair-button"),
  disconnect: document.getElementById("disconnect-button"),
  closeSettings: document.getElementById("close-settings"),
  mode: document.getElementById("mode-input"),
  nativeRow: document.getElementById("native-row"),
  modelStatus: document.getElementById("model-status"),
  localModel: document.getElementById("local-model"),
  downloadButton: document.getElementById("download-button"),
  syncButton: document.getElementById("sync-button"),
};

const state = {
  ws: null,
  authenticated: false,
  pairingSheet: false,
  retry: 0,
  reconnectTimer: null,
  heartbeat: null,
  context: null,
  stream: null,
  processor: null,
  micSource: null,
  micGain: null,
  micOn: false,
  micGeneration: 0,
  preRoll: [],
  noiseFloor: 0.003,
  voiceFrames: 0,
  quietFrames: 0,
  voicePending: false,
  turn: 0,
  route: null,
  turnTimer: null,
  startedAt: 0,
  firstAudio: false,
  decodeTail: Promise.resolve(),
  pendingAudio: 0,
  audioSequence: 0,
  playbackAt: 0,
  echoTailUntil: 0,
  recording: false,
  bubble: null,
  playing: [],
  source: null,
  stopping: false,
  chunks: [],
  localTurn: false,
  localQuestion: "",
  localHistory: [],
};

function wsOpen() {
  return state.authenticated && !!state.ws && state.ws.readyState === 1;
}

function useOffline() {
  if (!Native) return false;
  if (saved.mode === "offline") return true;
  if (saved.mode === "auto") return !wsOpen();
  return false;
}

function base64FromBytes(bytes) {
  let binary = "";
  for (let index = 0; index < bytes.length; index += 0x8000) {
    binary += String.fromCharCode.apply(null, bytes.subarray(index, index + 0x8000));
  }
  return btoa(binary);
}

function setStatus(text, online) {
  el.status.textContent = text;
  el.dot.classList.toggle("online", !!online);
}

function addBubble(kind, text) {
  const node = document.createElement("div");
  node.className = "bubble " + kind;
  node.textContent = text || "";
  el.conversation.appendChild(node);
  el.conversation.scrollTop = el.conversation.scrollHeight;
  return node;
}

function streamBubble(text) {
  if (!state.bubble) state.bubble = addBubble("jarvis", "");
  state.bubble.textContent += text;
  el.conversation.scrollTop = el.conversation.scrollHeight;
}

function endBubble() {
  state.bubble = null;
}

function baseUrl() {
  return (saved.server || location.origin).replace(/\/+$/, "");
}

function wsUrl() {
  return baseUrl().replace(/^http/, "ws") + "/ws";
}

function connect() {
  clearTimeout(state.reconnectTimer);
  if (Native && saved.mode === "offline") {
    setStatus("本地离线", true);
    return;
  }
  if (!saved.token) {
    setStatus("未配对");
    openSettings(true);
    return;
  }
  if (state.ws && state.ws.readyState <= 1) return;
  if (!state.voicePending && !state.recording && !state.source) setStatus("连接中…");
  let socket;
  try {
    socket = new WebSocket(wsUrl());
  } catch (error) {
    setStatus("地址无效");
    return;
  }
  state.ws = socket;
  state.authenticated = false;
  socket.onopen = () => {
    state.retry = 0;
    const monitorClient = Native && window.Capacitor.getPlatform?.() === "android" ? "android" : "browser";
    socket.send(JSON.stringify({ type: "hello", token: saved.token, speak: saved.speak, monitorClient }));
    clearInterval(state.heartbeat);
    state.heartbeat = setInterval(() => {
      if (socket.readyState === 1) socket.send(JSON.stringify({ type: "ping" }));
    }, 25000);
  };
  socket.onmessage = event => {
    if (state.ws !== socket) return;
    try {
      const message = JSON.parse(event.data);
      if (message.request !== undefined && (message.request !== state.turn || state.route !== "computer")) return;
      if (message.type === "status" && !state.authenticated) {
        state.authenticated = true;
        if (state.pairingSheet) {
          el.settings.hidden = true;
          state.pairingSheet = false;
        }
      }
      if (message.request === undefined && (
        (state.route === "local" && state.voicePending) ||
        (message.type === "status" && (state.recording || (state.voicePending && message.text === "已停止")))
      )) return;
      handle(message);
    } catch (error) {
      console.warn("无法解析消息", error);
    }
  };
  socket.onclose = event => {
    if (state.ws !== socket) return;
    state.ws = null;
    state.authenticated = false;
    if (state.route === "computer") stopPlayback(false);
    clearInterval(state.heartbeat);
    if (event.code === 4001) {
      saved.token = "";
      setStatus("配对失效，请重新配对");
      openSettings(true);
      return;
    }
    if (!state.voicePending && !state.recording && !state.source) setStatus(Native && saved.mode === "auto" ? "本地可用 · 正在重连" : "离线，正在重连");
    state.retry = Math.min(state.retry + 1, 5);
    state.reconnectTimer = setTimeout(connect, 1000 * state.retry);
  };
  socket.onerror = () => { if (!state.voicePending && !state.recording && !state.source) setStatus("连接失败"); };
}

function handle(message) {
  if (state.route && ["start", "transcript", "delta", "audio", "status"].includes(message.type)) watchTurn();
  switch (message.type) {
    case "status":
      setStatus(message.text || "就绪", true);
      break;
    case "transcript":
      addBubble("user", message.text);
      break;
    case "start":
      setStatus("回答中", true);
      endBubble();
      break;
    case "delta":
      streamBubble(message.text);
      break;
    case "reply":
      endBubble();
      addBubble("jarvis", message.text);
      break;
    case "audio":
      play(message.wav, message.seq);
      break;
    case "done":
      state.voicePending = false;
      clearTimeout(state.turnTimer);
      endBubble();
      if (!state.source && !state.playing.length && !state.pendingAudio) el.stop.hidden = true;
      setStatus(state.micOn ? "在听" : "麦克风已关闭", true);
      break;
    case "error":
      state.voicePending = false;
      clearTimeout(state.turnTimer);
      endBubble();
      if (!state.source && !state.playing.length && !state.pendingAudio) el.stop.hidden = true;
      addBubble("error", message.message || "出错了");
      setStatus("在听", true);
      break;
    case "warning":
      addBubble("system", message.message);
      break;
    case "pong":
      break;
    default:
      break;
  }
}

function bytesFromBase64(data) {
  const raw = atob(data);
  const bytes = new Uint8Array(raw.length);
  for (let index = 0; index < raw.length; index += 1) bytes[index] = raw.charCodeAt(index);
  return bytes;
}

async function ensureAudio() {
  if (!state.context) {
    try {
      state.context = new AudioContext({ sampleRate: 16000 });
    } catch (error) {
      state.context = new AudioContext();
    }
  }
  await state.context.resume();
}

function play(data, sequence) {
  if (!data || data.length < 100) return; // 空音频（44 字节头）直接跳过
  // WebSocket 和原生合成执行器都顺序发送。跳过重复或倒序旧包，允许失败片段留下序号空缺。
  if (Number.isInteger(sequence)) {
    if (sequence <= state.audioSequence) return;
    state.audioSequence = sequence;
  }
  const turn = state.turn;
  state.pendingAudio += 1;
  el.stop.hidden = false;
  state.decodeTail = state.decodeTail.then(async () => {
    if (turn !== state.turn) return;
    try {
      await ensureAudio();
      const buffer = await state.context.decodeAudioData(bytesFromBase64(data).buffer);
      if (turn !== state.turn) return;
      state.playing.push(buffer);
      el.stop.hidden = false;
      pump();
    } catch (error) {
      if (turn === state.turn) addBubble("error", "播报解码失败：" + error.message);
    } finally {
      if (turn === state.turn) {
        state.pendingAudio -= 1;
        if (!state.source && !state.playing.length && !state.pendingAudio && !state.voicePending) el.stop.hidden = true;
      }
    }
  });
}

function pump() {
  if (state.source || !state.playing.length || !state.context) return;
  const buffer = state.playing.shift();
  const source = state.context.createBufferSource();
  source.buffer = buffer;
  source.connect(state.context.destination);
  source.onended = () => {
    if (state.source === source) {
      state.source = null;
      state.echoTailUntil = performance.now() + 150;
    }
    pump();
    if (!state.source && !state.playing.length && !state.pendingAudio && !state.voicePending) el.stop.hidden = true;
  };
  state.source = source;
  state.playbackAt = state.context.currentTime;
  source.start();
  if (!state.firstAudio && state.startedAt) {
    state.firstAudio = true;
    observeFirstPlayback(state.turn, state.route, state.startedAt, state.context, state.playbackAt);
  }
}

function observeFirstPlayback(turn, route, startedAt, context, scheduledAt) {
  const deadline = performance.now() + 1000;
  function check() {
    if (turn !== state.turn || performance.now() > deadline) return;
    const output = context.getOutputTimestamp?.();
    const playingAt = output?.contextTime ?? context.currentTime;
    if (playingAt <= scheduledAt) {
      setTimeout(check, 20);
      return;
    }
    const ms = Math.round(performance.now() - startedAt);
    console.info("Jarvis 正式回复播放时钟启动", route, ms, "ms");
    if (route === "computer" && wsOpen()) {
      state.ws.send(JSON.stringify({ type: "playback_metric", request: turn, replyMs: ms }));
    }
  }
  check();
}

function stopPlayback(notify) {
  const previous = state.route;
  state.turn += 1;
  state.route = null;
  state.voicePending = false;
  state.localTurn = false;
  state.startedAt = 0;
  clearTimeout(state.turnTimer);
  state.decodeTail = Promise.resolve();
  state.pendingAudio = 0;
  state.audioSequence = 0;
  state.playing = [];
  if (state.source) {
    state.echoTailUntil = performance.now() + 150;
    state.source.onended = null;
    try { state.source.stop(); } catch (error) { /* 已停止 */ }
    state.source = null;
  }
  el.stop.hidden = true;
  if (notify && previous === "local" && Native) {
    Native.stop().catch(() => {});
  }
  if (notify && previous === "computer" && wsOpen()) {
    state.ws.send(JSON.stringify({ type: "stop" }));
  }
}

function beginTurn(route, startedAt = performance.now()) {
  stopPlayback(true);
  endBubble();
  state.route = route;
  state.startedAt = startedAt;
  state.firstAudio = false;
  state.voicePending = true;
  el.stop.hidden = false;
  watchTurn();
  return state.turn;
}

function watchTurn() {
  clearTimeout(state.turnTimer);
  const turn = state.turn;
  state.turnTimer = setTimeout(() => {
    if (turn !== state.turn || !state.voicePending) return;
    stopPlayback(true);
    endBubble();
    setStatus("回答超时，可以继续说话");
  }, 60000);
}

function matchesPlayback(pcm, sampleRate) {
  const buffer = state.source?.buffer;
  if (!buffer || !pcm.length) return false;
  const ref = buffer.getChannelData(0);
  const step = buffer.sampleRate / 16000;
  const mark = (state.context.currentTime - state.playbackAt) * buffer.sampleRate;
  const span = pcm.length * step;
  const start = Math.max(0, Math.floor(mark - span - buffer.sampleRate * 0.28));
  const end = Math.min(ref.length - Math.ceil(span), Math.floor(mark + buffer.sampleRate * 0.02));
  for (let pos = start; pos <= end; pos += Math.max(1, Math.round(sampleRate / 4000))) {
    let xy = 0, xx = 0, yy = 0;
    for (let i = 0; i < pcm.length; i += 8) {
      const x = pcm[i], y = ref[pos + Math.floor(i * step)];
      xy += x * y; xx += x * x; yy += y * y;
    }
    if (xx && yy && xy * xy > 0.45 * xx * yy) return true;
  }
  return false;
}

async function ensureMic(generation) {
  if (state.stream && state.processor) return;
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  if (generation !== state.micGeneration) {
    stream.getTracks().forEach(track => track.stop());
    return;
  }
  state.stream = stream;
  await ensureAudio();
  if (generation !== state.micGeneration) return;
  const source = state.context.createMediaStreamSource(stream);
  const processor = state.context.createScriptProcessor(1024, 1, 1);
  const muted = state.context.createGain();
  muted.gain.value = 0;
  processor.onaudioprocess = event => {
    if (!state.micOn) return;
    const frame = event.inputBuffer.getChannelData(0);
    const ratio = event.inputBuffer.sampleRate / 16000;
    const pcm = new Int16Array(Math.floor(frame.length / ratio));
    let energy = 0;
    for (let index = 0; index < pcm.length; index += 1) {
      const start = Math.floor(index * ratio);
      const end = Math.max(start + 1, Math.floor((index + 1) * ratio));
      let sum = 0;
      for (let sample = start; sample < end; sample += 1) sum += frame[sample];
      const value = sum / (end - start);
      energy += value * value;
      pcm[index] = Math.max(-32768, Math.min(32767, value * 32768));
    }
    const rms = Math.sqrt(energy / pcm.length);
    const frameMs = pcm.length / 16;
    const output = state.source || performance.now() < state.echoTailUntil;
    const voiced = output
      ? rms >= Math.max(0.018, state.noiseFloor * 3.5) && !matchesPlayback(pcm, event.inputBuffer.sampleRate)
      : rms >= Math.max(0.009, state.noiseFloor * 2.6);
    if (!state.recording) {
      state.preRoll.push(output && !voiced ? new Int16Array(pcm.length) : pcm);
      if (state.preRoll.length > Math.ceil(520 / frameMs)) state.preRoll.shift();
      state.voiceFrames = voiced ? state.voiceFrames + frameMs : 0;
      if (!voiced && !output) state.noiseFloor = Math.min(0.02, state.noiseFloor * 0.96 + rms * 0.04);
      if (state.voiceFrames < (output ? 240 : 110)) return;
      if (!useOffline() && !wsOpen()) return;
      if (state.voicePending || state.source || state.playing.length) {
        const playing = state.source;
        const route = state.route;
        const turn = state.turn;
        const detectedAt = performance.now();
        stopPlayback(true);
        if (playing && route === "computer" && wsOpen()) {
          const interruptMs = Math.round(state.voiceFrames + performance.now() - detectedAt);
          state.ws.send(JSON.stringify({ type: "playback_metric", request: turn, interruptMs }));
        }
        console.info("Jarvis 插话停播已提交", Math.round(state.voiceFrames), "ms 人声");
      }
      state.recording = true;
      state.quietFrames = 0;
      state.chunks = state.preRoll;
      state.preRoll = [];
      setStatus("正在收音", true);
      return;
    }
    state.chunks.push(pcm);
    state.quietFrames = voiced ? 0 : state.quietFrames + frameMs;
    const tail = state.chunks.length * frameMs < 3000 ? 448 : 640;
    if (state.quietFrames >= tail || state.chunks.length * frameMs >= 18000) sendUtterance();
  };
  source.connect(processor).connect(muted).connect(state.context.destination);
  state.processor = processor;
  state.micSource = source;
  state.micGain = muted;
  stream.getAudioTracks().forEach(track => {
    track.onended = () => {
      if (state.stream === stream) {
        stopMic();
        setStatus("麦克风已断开");
      }
    };
  });
}

async function toggleMic() {
  if (state.micOn) { stopMic(); return; }
  if (!window.isSecureContext) {
    addBubble("error", "当前地址不允许使用麦克风：请用 https 或 localhost 打开");
    return;
  }
  const generation = ++state.micGeneration;
  state.micOn = true;
  el.mic.classList.add("on");
  el.mic.setAttribute("aria-pressed", "true");
  el.mic.textContent = "关闭麦克风";
  setStatus("正在打开麦克风…", true);
  try {
    await ensureMic(generation);
  } catch (error) {
    if (generation !== state.micGeneration) return;
    stopMic();
    addBubble("error", "打不开麦克风：" + error.message);
    return;
  }
  if (generation === state.micGeneration) {
    setStatus("麦克风已开 · 在听", true);
    if (Native && useOffline()) Native.prepareVoice({ local: true, model: saved.localModel }).catch(() => {});
  }
}

function stopMic() {
  if (state.recording && state.chunks.reduce((total, chunk) => total + chunk.length, 0) >= 4800) sendUtterance();
  state.micGeneration += 1;
  state.micOn = false;
  state.recording = false;
  state.chunks = [];
  state.preRoll = [];
  state.voiceFrames = 0;
  state.noiseFloor = 0.003;
  if (state.processor) state.processor.onaudioprocess = null;
  for (const node of [state.micSource, state.processor, state.micGain]) node?.disconnect();
  state.stream?.getTracks().forEach(track => track.stop());
  state.micSource = state.processor = state.micGain = state.stream = null;
  el.mic.classList.remove("on");
  el.mic.setAttribute("aria-pressed", "false");
  el.mic.textContent = "打开麦克风";
  if (!state.voicePending) setStatus(wsOpen() || useOffline() ? "麦克风已关闭" : "未连接", wsOpen() || useOffline());
}

function sendUtterance() {
  state.recording = false;
  state.voiceFrames = 0;
  const chunks = state.chunks;
  state.chunks = [];
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  if (!total) {
    setStatus("在听", true);
    return;
  }
  const pcm = new Int16Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    pcm.set(chunk, offset);
    offset += chunk.length;
  }
  const startedAt = performance.now() - state.quietFrames;
  if (!useOffline() && wsOpen()) {
    const socket = state.ws;
    const request = beginTurn("computer", startedAt);
    socket.send(JSON.stringify({ type: "audio_begin", request }));
    socket.send(pcm.buffer);
    socket.send(JSON.stringify({ type: "audio_end", tailMs: Math.round(state.quietFrames) }));
    setStatus("识别中", true);
    return;
  }
  if (!Native || !useOffline()) {
    state.voicePending = false;
    setStatus("电脑未连接");
    return;
  }
  const turn = beginTurn("local", startedAt);
  setStatus("识别中（本地）", true);
  Native.transcribe({ pcm: base64FromBytes(new Uint8Array(pcm.buffer)), rate: 16000 })
    .then(result => {
      if (turn !== state.turn) return;
      const text = (result && result.text || "").trim();
      if (!text) {
        handle({ type: "error", message: "没听清，再说一次" });
        return;
      }
      addBubble("user", text);
      if (["停", "停一下", "停止", "停下", "先停一下", "别说了", "停止播报"].includes(text.replace(/[\s，。！？,.!?]+/g, ""))) {
        handle({ type: "done" });
        return;
      }
      askLocal(text);
    })
    .catch(error => {
      if (turn !== state.turn) return;
      handle({ type: "error", message: "本地识别失败：" + (error.message || error) });
    });
}

const ORIGIN_OFFLINE = "查看 Origin 工作表需要连接电脑。请在电脑打开工程，连接后再试。";

function isOriginSheetQuery(text) {
  const command = text.toLowerCase().replace(/[\s，,、。！？!?]/g, "")
    .replace(/^(?:请帮我|帮我|请)?(?:在origin|origin)?(?:当前)?/, "");
  return /^(?:(?:列出|查看)(?:当前工程的)?工作表|(?:当前工程)?有哪些工作表)$/.test(command);
}

function askLocal(text) {
  if (!Native) return;
  if (isOriginSheetQuery(text)) {
    handle({type: "reply", text: ORIGIN_OFFLINE});
    handle({type: "done"});
    return;
  }
  let notes = [];
  try {
    const stored = JSON.parse(localStorage.getItem("jarvis.localNotes") || "[]");
    if (Array.isArray(stored)) notes = stored.filter(note => typeof note === "string" && note.length <= 160).slice(0, 12);
  } catch (error) { console.warn("本地记忆无法读取"); }
  const note = text.match(/^(?:请|帮我|请帮我)?(?:记下|记住|记一下)[：:，, ]*(.{1,160})$/u);
  const forget = text.match(/^(?:请|帮我|请帮我)?忘掉[：:，, ]*(.{1,160})$/u);
  if (note || forget) {
    const value = (note || forget)[1].trim().replace(/[。！？]+$/u, "");
    if (value && !/^(?:这次|这回|本次|这轮)/u.test(value)) {
      const existed = notes.includes(value);
      notes = notes.filter(item => item !== value);
      if (note) notes.unshift(value);
      localStorage.setItem("jarvis.localNotes", JSON.stringify(notes.slice(0, 12)));
      handle({type: "reply", text: note ? `已记在这台手机。${value}。` : existed ? "已从这台手机忘掉。" : "手机本地没有这条记忆。"});
      handle({type: "done"});
      return;
    }
  }
  state.localTurn = true;
  state.localQuestion = text;
  setStatus("本地回答中", true);
  const turn = state.turn;
  Native.ask({ id: String(turn), text, speak: saved.speak, model: saved.localModel, history: state.localHistory, notes }).catch(error => {
    if (state.turn !== turn) return;
    state.localTurn = false;
    state.voicePending = false;
    addBubble("error", "本地对话失败：" + (error.message || error));
    setStatus("在听", true);
  });
}

function sendText(text) {
  if (useOffline()) {
    beginTurn("local");
    addBubble("user", text);
    askLocal(text);
    return;
  }
  if (!wsOpen()) {
    addBubble("system", isOriginSheetQuery(text) ? ORIGIN_OFFLINE : "还没连上电脑");
    return;
  }
  const request = beginTurn("computer");
  addBubble("user", text);
  state.ws.send(JSON.stringify({ type: "text", text, request }));
}

function openSettings(force) {
  state.pairingSheet = force;
  el.server.value = saved.server || (Native ? usbServer : location.origin);
  el.speak.checked = saved.speak;
  el.mode.value = saved.mode;
  if (el.nativeRow) el.nativeRow.hidden = !Native;
  el.settings.hidden = false;
  if (!force) el.settingsButton.blur();
  refreshModelStatus();
}

function refreshModelStatus() {
  if (!Native || !el.modelStatus) return;
  Native.status()
    .then(info => {
      const parts = [];
      parts.push(info.asr ? "语音识别 ✓" : "语音识别 未下载");
      parts.push(info.tts ? "语音合成 ✓" : "语音合成 未下载");
      const loaded = saved.localModel === "1.7" ? info.llmLarge : info.llm;
      parts.push(loaded ? "本地对话 ✓" : "本地对话 未下载");
      el.modelStatus.textContent = "本地模型：" + parts.join("，");
    })
    .catch(() => {});
}

async function syncProfile(syncId = "") {
  if (!Native) return;
  if (!saved.token) {
    if (syncId) {
      el.server.value = usbServer;
      openSettings(true);
      setStatus("请先输入电脑上的配对码");
    } else alert("先配对电脑，才能同步人设");
    return;
  }
  const base = syncId ? usbServer : baseUrl();
  const headers = { Authorization: "Bearer " + saved.token };
  let savedProfile = false;
  try {
    const response = await fetch(base + "/api/profile?format=compact" + (syncId ? "&sync=" + syncId : ""), {
      headers, signal: AbortSignal.timeout(10000),
    });
    if (syncId && response.status === 401) {
      openSettings(true);
      el.server.value = usbServer;
      setStatus("请重新输入电脑上的配对码");
      return;
    }
    if (!response.ok) throw new Error("电脑返回 " + response.status);
    const data = await response.json();
    await Native.saveProfile({ json: JSON.stringify(data) });
    savedProfile = true;
    if (syncId) {
      const receipt = await fetch(base + "/api/profile/receipt", {
        method: "POST", headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ sync: syncId, saved: true }), signal: AbortSignal.timeout(5000),
      });
      if (!receipt.ok) throw new Error("保存回执未送达");
      if (saved.server !== usbServer) {
        saved.server = usbServer;
        if (state.ws) {
          const old = state.ws;
          state.ws = null;
          old.onclose = null;
          clearInterval(state.heartbeat);
          old.close();
        }
      }
      if (saved.mode !== "offline") connect();
      addBubble("system", "人设已同步");
    } else alert("人设与记忆已同步到手机");
  } catch (error) {
    if (syncId) {
      if (!savedProfile) {
        await fetch(base + "/api/profile/receipt", {
          method: "POST", headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({ sync: syncId, saved: false }), signal: AbortSignal.timeout(5000),
        }).catch(() => {});
      }
      addBubble("error", "人设同步：" + error.message);
    } else alert("同步失败：" + error.message);
  }
}

async function pair() {
  const base = (el.server.value || "").trim().replace(/\/+$/, "");
  if (!base || !el.pair.value.trim()) {
    alert("请填电脑地址和配对码");
    return;
  }
  try {
    const response = await fetch(base + "/api/pair", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: el.pair.value.trim(), label: "Android " + (navigator.platform || "") }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "配对失败");
    saved.server = base;
    saved.token = data.token;
    if (state.ws) {
      const old = state.ws;
      state.ws = null;
      state.authenticated = false;
      clearInterval(state.heartbeat);
      old.close();
    }
    el.settings.hidden = true;
    setStatus("已配对，正在连接");
    connect();
  } catch (error) {
    alert("配对失败：" + error.message);
  }
}

el.form.addEventListener("submit", event => {
  event.preventDefault();
  const text = el.input.value.trim();
  if (!text) return;
  el.input.value = "";
  sendText(text);
});

el.mic.addEventListener("click", toggleMic);

el.stop.addEventListener("click", () => {
  stopPlayback(true);
  endBubble();
  setStatus("已停止", wsOpen() || useOffline());
});
el.settingsButton.addEventListener("click", () => openSettings(false));
if (el.mode) {
  el.mode.addEventListener("change", () => {
    stopPlayback(true);
    saved.mode = el.mode.value;
    if (saved.mode !== "offline") {
      connect();
    } else {
      clearTimeout(state.reconnectTimer);
      clearInterval(state.heartbeat);
      const socket = state.ws;
      state.ws = null;
      state.authenticated = false;
      socket?.close();
      setStatus("本地离线", true);
    }
  });
}
if (el.downloadButton) {
  el.downloadButton.addEventListener("click", () => {
    if (!Native) return;
    el.modelStatus.textContent = "本地模型：正在下载…";
    Native.downloadModels({ model: saved.localModel })
      .then(() => refreshModelStatus())
      .catch(error => { el.modelStatus.textContent = "本地模型：下载失败 " + (error.message || error); });
  });
}
if (el.localModel) {
  el.localModel.value = saved.localModel;
  el.localModel.addEventListener("change", () => {
    stopPlayback(true);
    endBubble();
    saved.localModel = el.localModel.value;
    setStatus(useOffline() ? "本地离线" : "就绪", wsOpen() || useOffline());
    refreshModelStatus();
  });
}
if (el.syncButton) {
  el.syncButton.addEventListener("click", () => syncProfile());
}
el.closeSettings.addEventListener("click", () => { el.settings.hidden = true; });
el.settings.addEventListener("click", event => {
  if (event.target === el.settings) el.settings.hidden = true; // 点遮罩也能关，底部按钮被系统手势条挡住时可用
});
el.pairButton.addEventListener("click", pair);
el.speak.addEventListener("change", () => {
  saved.speak = el.speak.checked;
  if (state.ws && state.ws.readyState === 1) {
    state.ws.send(JSON.stringify({ type: "prefer", speak: saved.speak }));
  }
});
el.disconnect.addEventListener("click", () => {
  saved.token = "";
  saved.server = "";
  clearTimeout(state.reconnectTimer);
  if (state.ws) state.ws.close();
  el.settings.hidden = true;
  setStatus("未配对");
});

window.addEventListener("beforeunload", () => {
  if (state.ws) state.ws.close();
  if (state.stream) state.stream.getTracks().forEach(track => track.stop());
});

const params = new URLSearchParams(location.search);
const qrCode = params.get("pair");
if (qrCode) el.pair.value = qrCode;
if (!saved.server && location.protocol.startsWith("http")) {
  saved.server = Native ? usbServer : location.origin;
}
if (Native) {
  navigator.serviceWorker?.getRegistration().then(registration => registration?.unregister()).catch(() => {});
  Native.addListener("usbSync", data => syncProfile(data.id));
  const current = data => state.route === "local" && data.id === String(state.turn);
  Native.addListener("delta", data => { if (current(data)) handle({ type: "delta", text: data.text }); });
  Native.addListener("audio", data => { if (current(data)) handle({ type: "audio", wav: data.wav, seq: data.seq }); });
  Native.addListener("done", data => {
    if (!current(data)) return;
    state.localTurn = false;
    if (state.localQuestion && data.text) {
      state.localHistory.push({ user: state.localQuestion.slice(0, 100), assistant: data.text.slice(0, 140) });
      state.localHistory = state.localHistory.slice(-6);
    }
    handle({ type: "done", text: data.text });
  });
  Native.addListener("error", data => {
    if (!current(data)) return;
    state.localTurn = false;
    handle({ type: "error", message: data.message });
  });
  Native.addListener("download", data => {
    if (el.modelStatus) el.modelStatus.textContent = "本地模型：下载中 " + data.index + "/" + data.total;
  });
}

if (Native && saved.mode === "offline") setStatus("本地离线", true);
else if (saved.token) connect();
else if (qrCode) { el.server.value = location.origin; pair(); }
else openSettings(true);

if (!Native && "serviceWorker" in navigator && window.isSecureContext) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
