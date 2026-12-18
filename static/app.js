(() => {
  const joinView = document.getElementById("join-view");
  const stageView = document.getElementById("stage-view");
  const joinForm = document.getElementById("join-form");
  const roomInput = document.getElementById("room-input");
  const pinInput = document.getElementById("pin-input");
  const errorBanner = document.getElementById("error-banner");
  const connectBtn = document.getElementById("connect-btn");

  const statusBadge = document.getElementById("status-badge");
  const roomLabel = document.getElementById("room-label");
  const statsLabel = document.getElementById("stats-label");
  const viewport = document.getElementById("viewport");
  const waitingOverlay = document.getElementById("waiting-overlay");
  const waitingText = document.getElementById("waiting-text");
  const screenImg = document.getElementById("screen-img");

  const fitBtn = document.getElementById("fit-btn");
  const pauseBtn = document.getElementById("pause-btn");
  const snapBtn = document.getElementById("snap-btn");
  const fullscreenBtn = document.getElementById("fullscreen-btn");
  const leaveBtn = document.getElementById("leave-btn");

  let ws = null;
  let pingTimer = null;
  let currentObjectUrl = null;
  let isPaused = false;
  let isFitMode = true;
  let frameCounter = 0;
  let lastFpsTick = performance.now();
  let currentFps = 0;
  let streamMeta = { width: null, height: null };
  let intentionalClose = false;

  function parseInitialParams() {
    const query = new URLSearchParams(window.location.search);
    const room = query.get("room");
    if (room) {
      roomInput.value = room;
    }
    if (window.location.hash.startsWith("#")) {
      const hashParams = new URLSearchParams(window.location.hash.slice(1));
      const pin = hashParams.get("pin");
      if (pin) {
        pinInput.value = pin;
      }
    }
  }

  function showError(message) {
    errorBanner.textContent = message;
    errorBanner.classList.remove("hidden");
  }

  function clearError() {
    errorBanner.textContent = "";
    errorBanner.classList.add("hidden");
  }

  function setStatus(text, kind) {
    statusBadge.textContent = text;
    statusBadge.className = `badge badge-${kind}`;
  }

  function updateStatsText() {
    const parts = [];
    if (streamMeta.width && streamMeta.height) {
      parts.push(`${streamMeta.width}x${streamMeta.height}`);
    } else if (screenImg.naturalWidth && screenImg.naturalHeight) {
      parts.push(`${screenImg.naturalWidth}x${screenImg.naturalHeight}`);
    }
    parts.push(`${currentFps} fps`);
    statsLabel.textContent = parts.join(" • ");
  }

  function cleanupSocket() {
    if (pingTimer) {
      clearInterval(pingTimer);
      pingTimer = null;
    }
    if (ws) {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
        ws.close();
      }
      ws = null;
    }
  }

  function revokeImageUrl() {
    if (currentObjectUrl) {
      URL.revokeObjectURL(currentObjectUrl);
      currentObjectUrl = null;
    }
  }

  function returnToJoin(errorMessage = "") {
    intentionalClose = true;
    cleanupSocket();
    stageView.classList.add("hidden");
    joinView.classList.remove("hidden");
    screenImg.classList.add("hidden");
    waitingOverlay.classList.remove("hidden");
    revokeImageUrl();
    connectBtn.disabled = false;
    if (errorMessage) {
      showError(errorMessage);
    }
  }

  async function connectToRoom(roomId, pin) {
    clearError();
    connectBtn.disabled = true;
    intentionalClose = false;

    try {
      const checkResp = await fetch(`/api/rooms/${encodeURIComponent(roomId)}`);
      if (!checkResp.ok) {
        connectBtn.disabled = false;
        showError(
          checkResp.status === 404
            ? "Room belum aktif atau ID salah."
            : "Format Room ID tidak valid."
        );
        return;
      }
    } catch {
      connectBtn.disabled = false;
      showError("Gagal menghubungi server relay.");
      return;
    }

    joinView.classList.add("hidden");
    stageView.classList.remove("hidden");
    roomLabel.textContent = `Room: ${roomId}`;
    waitingText.textContent = "Menghubungkan ke stream...";
    waitingOverlay.classList.remove("hidden");
    screenImg.classList.add("hidden");
    setStatus("Menghubungkan...", "connecting");

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${protocol}//${window.location.host}/ws/viewer/${encodeURIComponent(
      roomId
    )}?pin=${encodeURIComponent(pin)}`;

    ws = new WebSocket(wsUrl);
    ws.binaryType = "blob";

    ws.onopen = () => {
      setStatus("Live", "live");
      waitingText.textContent = "Menunggu frame layar dari host...";
      frameCounter = 0;
      lastFpsTick = performance.now();
      pingTimer = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 15000);
    };

    ws.onmessage = (event) => {
      if (typeof event.data === "string") {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === "meta") {
            streamMeta = { width: msg.width, height: msg.height };
            updateStatsText();
          }
        } catch {
          // Ignore malformed control payload
        }
        return;
      }

      if (isPaused) {
        return;
      }

      const nextUrl = URL.createObjectURL(event.data);
      const oldUrl = currentObjectUrl;
      currentObjectUrl = nextUrl;
      screenImg.src = nextUrl;

      if (screenImg.classList.contains("hidden")) {
        screenImg.classList.remove("hidden");
        waitingOverlay.classList.add("hidden");
      }

      if (oldUrl) {
        URL.revokeObjectURL(oldUrl);
      }

      frameCounter += 1;
      const now = performance.now();
      if (now - lastFpsTick >= 1000) {
        currentFps = Math.round((frameCounter * 1000) / (now - lastFpsTick));
        frameCounter = 0;
        lastFpsTick = now;
        updateStatsText();
      }
    };

    ws.onclose = (event) => {
      if (pingTimer) {
        clearInterval(pingTimer);
        pingTimer = null;
      }
      if (intentionalClose) {
        return;
      }

      if (event.code === 4003) {
        returnToJoin("PIN akses salah. Periksa kembali PIN dari host.");
        return;
      }
      if (event.code === 4004) {
        returnToJoin("Room tidak ditemukan atau host sudah berhenti.");
        return;
      }
      if (event.code === 4000) {
        setStatus("Host Berhenti", "offline");
        waitingOverlay.classList.remove("hidden");
        screenImg.classList.add("hidden");
        waitingText.textContent = "Host telah mengakhiri sesi berbagi layar.";
        return;
      }

      setStatus("Terputus", "offline");
      waitingOverlay.classList.remove("hidden");
      waitingText.textContent = "Koneksi terputus. Klik Keluar lalu gabung ulang.";
    };
  }

  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const roomId = roomInput.value.trim();
    const pin = pinInput.value.trim();
    if (!roomId || !pin) {
      showError("Room ID dan PIN wajib diisi.");
      return;
    }
    connectToRoom(roomId, pin);
  });

  fitBtn.addEventListener("click", () => {
    isFitMode = !isFitMode;
    viewport.classList.toggle("fit-mode", isFitMode);
    viewport.classList.toggle("actual-mode", !isFitMode);
    fitBtn.textContent = isFitMode ? "Sesuaikan Layar" : "Ukuran Asli 1:1";
    fitBtn.classList.toggle("active", !isFitMode);
  });

  pauseBtn.addEventListener("click", () => {
    isPaused = !isPaused;
    pauseBtn.textContent = isPaused ? "Lanjutkan" : "Jeda";
    pauseBtn.classList.toggle("active", isPaused);
    setStatus(isPaused ? "Dijeda" : "Live", isPaused ? "connecting" : "live");
  });

  snapBtn.addEventListener("click", () => {
    if (!screenImg.src || screenImg.classList.contains("hidden")) {
      return;
    }
    const canvas = document.createElement("canvas");
    canvas.width = screenImg.naturalWidth;
    canvas.height = screenImg.naturalHeight;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(screenImg, 0, 0);
    const link = document.createElement("a");
    link.download = `screenshare-${Date.now()}.png`;
    link.href = canvas.toDataURL("image/png");
    link.click();
  });

  fullscreenBtn.addEventListener("click", async () => {
    if (!document.fullscreenElement) {
      await stageView.requestFullscreen().catch(() => {});
    } else {
      await document.exitFullscreen().catch(() => {});
    }
  });

  leaveBtn.addEventListener("click", () => {
    returnToJoin("");
  });

  parseInitialParams();
})();
