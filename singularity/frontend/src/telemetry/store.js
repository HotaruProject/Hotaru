const DEFAULT_MODULES = [
  "config",
  "help",
  "info",
  "loader",
  "logger",
  "power",
  "presets",
  "security",
  "singularity",
  "translator",
  "updater",
];

function createInitialDebugEvents(now = Date.now()) {
  return [
    {
      seq: 1,
      ts: now - 3200,
      level: "info",
      component: "node.probe",
      event: "probe_online",
      detail: "kernel=Linux-x64 mode=read_only",
    },
    {
      seq: 2,
      ts: now - 2100,
      level: "info",
      component: "relay.inline",
      event: "ready_set",
      detail: "bot=verified transport=mtproto",
    },
    {
      seq: 3,
      ts: now - 900,
      level: "debug",
      component: "observatory",
      event: "telemetry_sync",
      detail: "constellations=11 tasks=3",
    },
  ];
}

function createInitialSnapshot(mode) {
  const now = Date.now();
  if (mode === "live") {
    return { seq: 0, timestamp: now, source: "live", connectionStatus: "connecting" };
  }
  return {
    seq: 0,
    timestamp: now,
    source: mode,
    collector: "mock.probe",
    connectionStatus: "mock",
    system: {
      cpuPercent: 16.4,
      cpuCores: 8,
      loadAvg: [0.38, 0.34, 0.29],
      ramUsedBytes: 3.42 * 1024 ** 3,
      ramTotalBytes: 8.0 * 1024 ** 3,
      ramPercent: 42.8,
      swapUsedBytes: 0,
      swapTotalBytes: 2.0 * 1024 ** 3,
      swapPercent: 0,
      diskUsedBytes: 6.4 * 1024 ** 3,
      diskTotalBytes: 32.0 * 1024 ** 3,
      diskPercent: 20.0,
      netRxBytes: 184_520_192,
      netTxBytes: 62_914_560,
      netRxRateBps: 18_432,
      netTxRateBps: 6_144,
      uptimeSeconds: 172_845,
      hostname: "singularity-node",
      kernel: "Linux 6.x",
      arch: "x64",
    },
    userbot: {
      online: true,
      uptimeSeconds: 4_812,
      loadedModulesCount: DEFAULT_MODULES.length,
      loadedModules: [...DEFAULT_MODULES],
      activeTasks: 3,
      mtConnected: true,
      inlineBotReady: true,
      kernelSuspended: false,
      prefix: ".",
    },
    debugEvents: createInitialDebugEvents(now),
  };
}

export class MetricsStore {
  constructor(options = {}) {
    const initialMode =
      String(options.mode || "live").toLowerCase() === "mock" ? "mock" : "live";
    this._mode = initialMode;
    this._readMetrics = options.readMetrics || readMetrics;
    this._mockIntervalMs = Number(options.mockIntervalMs ?? 1100);
    this._pollIntervalMs = Number(options.pollIntervalMs ?? 2000);

    this._seq = 0;
    this._snapshot = createInitialSnapshot(initialMode);
    this._listeners = new Set();

    this._mockTimer = null;
    this._pollTimer = null;
    this._generation = 0;
    this._mockTick = 0;

    if (options.autoStart !== false) {
      this.start();
    }
  }

  getMode() {
    return this._mode;
  }

  getStatus() {
    return this._snapshot.connectionStatus;
  }

  getSnapshot() {
    return this._snapshot;
  }

  subscribe(listener) {
    if (typeof listener !== "function") return () => {};
    this._listeners.add(listener);
    return () => {
      this._listeners.delete(listener);
    };
  }

  _notify() {
    const snap = this._snapshot;
    for (const cb of this._listeners) {
      try {
        cb(snap);
      } catch {}
    }
  }

  setMode(nextMode) {
    const normalized =
      String(nextMode || "").toLowerCase() === "mock" ? "mock" : "live";
    if (this._mode === normalized) {
      return this._mode;
    }
    this.stop();
    this._mode = normalized;
    this._snapshot = createInitialSnapshot(normalized);
    this._notify();
    this.start();
    return this._mode;
  }

  start() {
    this.stop();
    if (this._mode === "mock") {
      this._startMockGenerator();
    } else {
      this._poll(this._generation);
    }
  }

  stop() {
    this._generation += 1;
    clearTimeout(this._pollTimer);
    clearInterval(this._mockTimer);
  }

  _startMockGenerator() {
    const mockTemplates = [
      ["debug", "node.probe", "telemetry_tick", "sampling /proc/stat /proc/meminfo"],
      ["info", "observatory", "dispatch_ok", "cmd=dash latency_ms=14"],
      ["debug", "relay.mtproto", "ping_ack", "dc=2 rtt_ms=28"],
      ["info", "sanctuary", "state_checkpoint", "ns=singularity wal=clean"],
    ];

    const stepMock = () => {
      this._mockTick += 1;
      const t = this._mockTick;
      const prev = this._snapshot;
      const cpu = Number(
        (21.5 + Math.sin(t * 0.43) * 9.4 + Math.cos(t * 0.19) * 3.8).toFixed(1)
      );
      const ramPct = Number((44.0 + Math.sin(t * 0.17) * 3.6).toFixed(1));
      const ramTotal = 8 * 1024 ** 3;
      const ramUsed = Math.round((ramPct / 100) * ramTotal);
      const rxRate = Math.round(16_384 + Math.abs(Math.sin(t * 0.61)) * 42_000);
      const txRate = Math.round(5_120 + Math.abs(Math.cos(t * 0.47)) * 19_000);

      this._seq += 1;
      const nextEvents = Array.isArray(prev.debugEvents)
        ? prev.debugEvents.slice(-23)
        : [];
      const [level, component, event, detail] =
        mockTemplates[t % mockTemplates.length];
      nextEvents.push({
        seq: this._seq + 3,
        ts: Date.now(),
        level,
        component,
        event,
        detail: `${detail} cpu=${cpu}%`,
      });

      this._snapshot = {
        seq: this._seq,
        timestamp: Date.now(),
        source: "mock",
        collector: "mock.probe",
        connectionStatus: "mock",
        system: {
          ...prev.system,
          cpuPercent: Math.max(1.2, Math.min(98.5, cpu)),
          loadAvg: [
            Number((0.35 + Math.abs(Math.sin(t * 0.21)) * 0.45).toFixed(2)),
            0.39,
            0.32,
          ],
          ramUsedBytes: ramUsed,
          ramTotalBytes: ramTotal,
          ramPercent: ramPct,
          netRxBytes: prev.system.netRxBytes + rxRate,
          netTxBytes: prev.system.netTxBytes + txRate,
          netRxRateBps: rxRate,
          netTxRateBps: txRate,
          uptimeSeconds: prev.system.uptimeSeconds + 1,
        },
        userbot: {
          ...prev.userbot,
          online: true,
          uptimeSeconds: prev.userbot.uptimeSeconds + 1,
          loadedModulesCount: DEFAULT_MODULES.length,
          loadedModules: [...DEFAULT_MODULES],
          activeTasks: 2 + (t % 3),
        },
        debugEvents: nextEvents,
      };
      this._notify();
    };

    stepMock();
    this._mockTimer = setInterval(stepMock, this._mockIntervalMs);
  }

  async _poll(generation) {
    let status = "offline";
    let metrics;
    try {
      const result = await this._readMetrics();
      metrics = result?.metrics;
      if (metrics) status = "connected";
    } catch (error) {
      if (error?.type === "UNAUTHORIZED" || error?.parameters?.code === "OWNER_ONLY") {
        status = "locked";
      }
    }

    if (generation !== this._generation) return;
    this._seq += 1;
    this._snapshot = {
      ...createInitialSnapshot("live"),
      ...metrics,
      seq: this._seq,
      connectionStatus: status,
    };
    this._notify();

    if (status !== "locked" && generation === this._generation) {
      this._pollTimer = setTimeout(() => this._poll(generation), this._pollIntervalMs);
    }
  }

  destroy() {
    this.stop();
    this._listeners.clear();
  }
}

export function readServerlessMetrics() {
  const webApp = globalThis.Telegram?.WebApp;
  if (!webApp?.initData || !webApp.Serverless?.call) {
    return Promise.reject({ type: "UNAUTHORIZED" });
  }
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Telemetry request timed out")), 8000);
    try {
      webApp.Serverless.call("readMetrics", (error, result) => {
        clearTimeout(timer);
        if (error) reject(error);
        else resolve(result);
      });
    } catch (error) {
      clearTimeout(timer);
      reject(error);
    }
  });
}

async function readMetrics() {
  if (!globalThis.location?.hostname.endsWith(".trycloudflare.com")) return readServerlessMetrics();
  const initData = globalThis.Telegram?.WebApp?.initData;
  if (!initData) throw { type: "UNAUTHORIZED" };
  const response = await fetch("/api/metrics", {
    headers: { Authorization: `tma ${initData}` },
    signal: AbortSignal.timeout(8000),
  });
  if (response.status === 403) throw { type: "UNAUTHORIZED" };
  if (!response.ok) throw new Error("Telemetry request failed");
  return response.json();
}
