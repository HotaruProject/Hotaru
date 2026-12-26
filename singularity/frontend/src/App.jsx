import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CameraDirector } from "./scene/camera.js";
import { SceneRenderer } from "./scene/renderer.js";
import { MetricsStore } from "./telemetry/store.js";
import Header from "./ui/Header.jsx";
import TelemetryPanel from "./ui/TelemetryPanel.jsx";

function resolveRuntimeOptions() {
  const params = new URLSearchParams(window.location.search);
  const duration = params.get("duration");
  const durationMs = duration === null ? 2200 : Number(duration);
  return {
    mode: import.meta.env.DEV && params.get("mode") === "mock" ? "mock" : "live",
    durationMs: Number.isFinite(durationMs) ? Math.max(0, durationMs) : 2200,
  };
}

export default function App() {
  const options = useMemo(() => resolveRuntimeOptions(), []);
  const canvasRef = useRef(null);
  const rendererRef = useRef(null);

  const director = useMemo(
    () => new CameraDirector({ durationMs: options.durationMs }),
    [options.durationMs]
  );

  const metricsStore = useMemo(
    () =>
      new MetricsStore({
        mode: options.mode,
        autoStart: false,
      }),
    [options.mode]
  );

  const [shotState, setShotState] = useState(() => director.getState());
  const [snapshot, setSnapshot] = useState(() => metricsStore.getSnapshot());
  const [panelExpanded, setPanelExpanded] = useState(false);

  const goToSatellite = useCallback(() => {
    if (director.isInputLocked) return;
    director.goTo("satellite");
  }, [director]);

  const goToSingularity = useCallback(() => {
    if (director.isInputLocked) return;
    director.goTo("singularity");
  }, [director]);

  const goToOverview = useCallback(() => {
    if (director.isInputLocked) return;
    setPanelExpanded(false);
    director.goTo("overview");
  }, [director]);

  useEffect(() => {
    try {
      window.Telegram?.WebApp?.ready?.();
      window.Telegram?.WebApp?.expand?.();
    } catch {}

    window.__director = director;
    window.__metrics = metricsStore;
    window.__summary = metricsStore.getSnapshot();

    const unsubscribeDirector = director.onShotChange((payload) => {
      setShotState(director.getState());
      if (payload.phase === "complete" && payload.shot === "satellite") {
        setPanelExpanded(true);
      } else if (payload.phase === "start" && payload.targetShot !== "satellite") {
        setPanelExpanded(false);
      }
    });
    const unsubscribeMetrics = metricsStore.subscribe((next) => {
      window.__summary = next;
      setSnapshot(next);
    });

    metricsStore.start();

    const onKeyDown = (event) => {
      if (event.key === "Escape" && director.currentShot === "satellite") {
        goToOverview();
      }
    };
    window.addEventListener("keydown", onKeyDown);

    return () => {
      window.removeEventListener("keydown", onKeyDown);
      unsubscribeDirector();
      unsubscribeMetrics();
      metricsStore.stop();
    };
  }, [director, metricsStore, goToOverview]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return undefined;
    const renderer = new SceneRenderer(canvas, director, {
      onSatelliteTap: goToSatellite,
      onBackgroundTap: goToOverview,
    });
    rendererRef.current = renderer;
    window.__scene = renderer;
    renderer.start();
    return () => {
      renderer.dispose();
      rendererRef.current = null;
    };
  }, [director, goToSatellite, goToOverview]);

  const showPanel =
    shotState.currentShot === "satellite" &&
    !shotState.isTransitioning;

  return (
    <div
      className="singularity-root"
      data-shot={shotState.currentShot}
      data-transitioning={String(shotState.isTransitioning)}
    >
      <canvas
        ref={canvasRef}
        className="scene-canvas"
        data-testid="singularity-canvas"
      />

      <div className="vignette-overlay" />

      <Header status={snapshot.connectionStatus || "connecting"} />

      {showPanel ? (
        <TelemetryPanel
          snapshot={snapshot}
          expanded={panelExpanded}
          onToggle={() => setPanelExpanded((value) => !value)}
        />
      ) : null}
    </div>
  );
}
