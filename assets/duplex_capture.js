// 18769 诊断页。沿用 Demo 协议和控件，保活帧与真实收音分别计数。
(() => {
  const share = document.createElement("button");
  share.type = "button";
  share.textContent = "将当前语音密钥保存给桌面 Jarvis";
  els.apiKey.insertAdjacentElement("afterend", share);
  share.addEventListener("click", async () => {
    if (!requireApiKey()) return;
    try {
      const result = await fetch("/api/share-desktop-key", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({api_key:els.apiKey.value.trim()})});
      if (!result.ok) throw new Error();
      share.textContent = "已存入 Windows 凭据管理器";
    } catch { share.textContent = "保存失败，点击重试"; }
  });
  let ready = false, generation = 0, callbacks = 0, real = 0, padding = 0;
  let peak = 0, pending = 0, queueMs = 0, turn = 0, lastReport = 0;
  let prepared, preparing, lastFrame = 0, watchdog;
  const state = setHeroState, originalStop = stopRecording;
  const report = name => logEventLine("local", name,
    `轮=${turn} t_ms=${Math.round(performance.now())} 采集回调=${callbacks} 真实帧=${real} 补零=${padding} 峰值=${peak.toFixed(4)} 排队_ms=${Math.round(queueMs)}`);
  setHeroState = (text, kind) => {
    if (kind === "listening" && !ready) return state("等待麦克风数据", "connecting");
    state(text, kind);
  };
  function prepare() {
    if (!els.apiKey.value.trim()) return;
    if (!prepared || prepared.state === "closed") prepared = new AudioContext();
    prepared.resume().catch(() => {});
  }
  for (const button of [els.heroConnectBtn, els.connectBtn]) button.addEventListener("click", prepare, true);
  stopRecording = async options => {
    ++generation;
    ready = false;
    clearInterval(watchdog);
    if (preparing) { preparing.getTracks().forEach(t => t.stop()); preparing = null; }
    return originalStop(options);
  };
  startRecording = async () => {
    if (recording || !sessionId) return;
    const id = sessionId, run = ++generation;
    ready = false;
    clearInputAudioBuffer();
    const capture = await navigator.mediaDevices.getUserMedia({
      audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true}
    });
    if (id !== sessionId || generation !== run) { capture.getTracks().forEach(t => t.stop()); return; }
    preparing = mediaStream = capture;
    recorderContext = prepared || new AudioContext();
    prepared = null;
    const ctx = recorderContext, track = capture.getAudioTracks()[0];
    const fault = message => { ready = false; state(message, "error"); };
    try {
      ctx.resume().catch(() => fault("音频暂停，请点击麦克风恢复"));
      track.onended = () => { if (run === generation) fault("麦克风已断开，请重新接通"); };
      track.onmute = () => { if (run === generation) fault("麦克风输入中断"); };
      ctx.onstatechange = () => {
        if (run === generation && ctx.state !== "running") fault("音频已暂停，请点击麦克风恢复");
      };
      recorderSource = ctx.createMediaStreamSource(capture);
      recorderNode = ctx.createScriptProcessor(RECORDER_BUFFER_SIZE, 1, 1);
      recorderNode.onaudioprocess = event => {
        if (run !== generation || micMuted || !recording || track.muted || track.readyState !== "live" || ctx.state !== "running") return;
        const samples = event.inputBuffer.getChannelData(0);
        lastFrame = performance.now();
        callbacks++;
        let level = 0;
        for (const x of samples) level = Math.max(level, Math.abs(x));
        peak = Math.max(peak, level);
        els.meterFill.style.width = Math.min(100, Math.round(level * 140)) + "%";
        appendInputAudio(downsampleToPcm16(samples, ctx.sampleRate));
        if (!ready) { ready = true; state("正在听…", "listening"); report("收到真实采集帧"); }
      };
      recorderSource.connect(recorderNode);
      recorderNode.connect(ctx.destination);
      recording = true;
      preparing = null;
      lastFrame = performance.now();
      watchdog = setInterval(() => {
        if (recording && !micMuted && performance.now() - lastFrame > 2000)
          fault("麦克风无采集回调，请检查输入或重新接通");
      }, 1000);
      startInputAudioFramePump();
      updateMicUi();
      showCallPage();
      setHeroState("等待麦克风数据", "connecting");
    } catch (error) {
      await stopRecording({commit: false});
      throw error;
    }
  };
  nextInputAudioFrame = () => {
    const frame = recording && !micMuted && ready && takeInputAudioFrame();
    if (frame) real++; else padding++;
    if (performance.now() - lastReport >= 2000) {
      report("上行采集统计");
      lastReport = performance.now();
      peak = 0;
    }
    return frame || SILENCE_FRAME_BYTES;
  };
  const post = postJSON;
  postJSON = async (url, payload, ...args) => {
    if (url === "/api/audio" && payload.session_id !== sessionId) return;
    return post(url, payload, ...args);
  };
  const enqueue = queueAudio;
  queueAudio = bytes => {
    const at = performance.now();
    if (pending >= 100) { state("语音上行已积压，请重新接通", "error"); return; }
    pending++;
    enqueue(bytes);
    sendChain.finally(() => { pending--; queueMs = performance.now() - at; });
  };
  const toggle = toggleMicrophone;
  toggleMicrophone = async () => {
    ready = false;
    if (recorderContext?.state === "suspended") await recorderContext.resume().catch(() => {});
    if (recording && mediaStream?.getAudioTracks()[0]?.readyState === "ended") {
      await stopRecording({commit: false});
      micMuted = true;
    }
    return toggle();
  };
  const upstream = handleUpstream;
  let firstAudio = true;
  handleUpstream = message => {
    const name = message.event?.type || "";
    if (name.endsWith("transcription.started")) { turn++; firstAudio = true; }
    if (/transcription\.(started|delta|completed|failed)$/.test(name)) report(name);
    if (name === "response.output_audio.delta" && firstAudio) { firstAudio = false; report("回复首包"); }
    upstream(message);
    if (name === "response.output_audio.delta" && pcmPlayer && !pcmPlayer.jarvisObserved) {
      pcmPlayer.jarvisObserved = true;
      const player = pcmPlayer;
      const timer = setInterval(() => {
        if (player !== pcmPlayer || !sessionId) return clearInterval(timer);
        const ctx = player.ctx;
        if (player.audio && !player.audio.paused && player.audio.currentTime > 0) {
          clearInterval(timer); report("播放器开始");
        } else if (ctx && ctx.state === "running" && player.nextTime > 0 &&
                   ctx.getOutputTimestamp?.().contextTime > 0) {
          clearInterval(timer); report("音频上下文已运行");
        }
      }, 20);
    }
  };
  els.recordBtn.addEventListener("click", () => {
    if (recorderContext?.state === "suspended") recorderContext.resume().catch(() => {});
  }, true);
})();
