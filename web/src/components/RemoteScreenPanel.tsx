import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from "react";

const FRAME_H264_DELTA = 0x00;
const FRAME_H264_CONFIG = 0x01;
const FRAME_H264_KEY = 0x02;
const FRAME_PNG_SNAPSHOT = 0x10;

type QualityPreset = "fast" | "balanced" | "sharp";
type DisplayMode = "virtual" | "mirror";

const QUALITY_CONFIG: Record<
  QualityPreset,
  {
    mirrorLabel: string;
    virtualLabel: string;
    virtualRes: string;
    maxSize: number;
    maxFps: number;
    bitRate: number;
    snapFps: number;
  }
> = {
  fast: {
    mirrorLabel: "流畅 960p/30",
    virtualLabel: "720p/60 (1280×720)",
    virtualRes: "1280x720",
    maxSize: 960,
    maxFps: 30,
    bitRate: 3_500_000,
    snapFps: 4,
  },
  balanced: {
    mirrorLabel: "均衡 1280p/60",
    virtualLabel: "900p/60 (1600×900)",
    virtualRes: "1600x900",
    maxSize: 1280,
    maxFps: 60,
    bitRate: 6_000_000,
    snapFps: 3,
  },
  sharp: {
    mirrorLabel: "高清 1600p/60",
    virtualLabel: "1080p/60 (1920×1080)",
    virtualRes: "1920x1080",
    maxSize: 1600,
    maxFps: 60,
    bitRate: 8_000_000,
    snapFps: 3,
  },
};

const SPECIAL_KEY_MAP: Record<string, string> = {
  Enter: "enter",
  Backspace: "backspace",
  Escape: "esc",
  Tab: "tab",
  ArrowUp: "up",
  ArrowDown: "down",
  ArrowLeft: "left",
  ArrowRight: "right",
};

function hasWebCodecs(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof (window as unknown as { VideoDecoder?: unknown }).VideoDecoder === "function" &&
    typeof (window as unknown as { EncodedVideoChunk?: unknown }).EncodedVideoChunk === "function"
  );
}

function extractAvcCodec(annexB: Uint8Array): string {
  const hex = (b: number) => b.toString(16).padStart(2, "0").toUpperCase();
  for (let i = 0; i < annexB.length - 5; i++) {
    let startLen = 0;
    if (annexB[i] === 0 && annexB[i + 1] === 0 && annexB[i + 2] === 1) {
      startLen = 3;
    } else if (
      annexB[i] === 0 &&
      annexB[i + 1] === 0 &&
      annexB[i + 2] === 0 &&
      annexB[i + 3] === 1
    ) {
      startLen = 4;
    }
    if (startLen > 0) {
      const nalIdx = i + startLen;
      const nalType = annexB[nalIdx] & 0x1f;
      if (nalType === 7 && nalIdx + 3 < annexB.length) {
        return `avc1.${hex(annexB[nalIdx + 1])}${hex(annexB[nalIdx + 2])}${hex(annexB[nalIdx + 3])}`;
      }
      i = nalIdx;
    }
  }
  return "avc1.42E01E";
}

function bytesEqual(a: Uint8Array | null, b: Uint8Array): boolean {
  if (!a || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

export interface RemoteScreenHandle {
  isConnected: () => boolean;
  ensureConnected: (timeoutMs?: number) => Promise<boolean>;
}

interface RemoteScreenPanelProps {
  adbFound: boolean;
  hasDevice: boolean;
  compact?: boolean;
  onConnectionChange?: (connected: boolean) => void;
}

export const RemoteScreenPanel = forwardRef<RemoteScreenHandle, RemoteScreenPanelProps>(
  function RemoteScreenPanel(
    {
      adbFound,
      hasDevice,
      compact = false,
      onConnectionChange,
    },
    ref
  ) {
  const [displayMode, setDisplayMode] = useState<DisplayMode>("virtual");
  const [quality, setQuality] = useState<QualityPreset>("fast");
  const [connected, setConnected] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [activeMode, setActiveMode] = useState<"h264" | "snapshot" | null>(null);
  const [activeDisplayMode, setActiveDisplayMode] = useState<DisplayMode>("virtual");
  const [inputMode, setInputMode] = useState<"uhid" | "adb" | null>(null);
  const [inputWarning, setInputWarning] = useState<string | null>(null);
  const [resolution, setResolution] = useState<string>("-");
  const [statusText, setStatusText] = useState("点击「连接画面」在浏览器内实时查看并操控真机。");
  const [fps, setFps] = useState(0);
  const [snapshotSrc, setSnapshotSrc] = useState<string | null>(null);
  const [textInput, setTextInput] = useState("");
  const [focused, setFocused] = useState(false);

  const stageRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const ctxRef = useRef<CanvasRenderingContext2D | null>(null);
  const imgRef = useRef<HTMLImageElement | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const decoderRef = useRef<VideoDecoder | null>(null);
  const pendingFrameRef = useRef<VideoFrame | null>(null);
  const rafIdRef = useRef<number | null>(null);
  const configBufRef = useRef<Uint8Array | null>(null);
  const waitingKeyRef = useRef(true);
  const frameCountRef = useRef(0);
  const tsRef = useRef(0);
  const snapUrlRef = useRef<string | null>(null);
  const inputModeRef = useRef<"uhid" | "adb" | null>(null);
  const lastHoverTRef = useRef(0);
  const pointerDownRef = useRef<{ x: number; y: number; t: number; button: number; lastMoveT: number } | null>(null);
  const streamReadyRef = useRef(false);
  const settleTimerRef = useRef<number | null>(null);
  const readyWaitersRef = useRef<Array<(ok: boolean) => void>>([]);

  const flushReadyWaiters = useCallback((ok: boolean) => {
    if (settleTimerRef.current !== null) {
      window.clearTimeout(settleTimerRef.current);
      settleTimerRef.current = null;
    }
    const waiters = readyWaitersRef.current.splice(0);
    for (const resolve of waiters) {
      resolve(ok);
    }
  }, []);

  const cleanupDecoder = useCallback(() => {
    if (rafIdRef.current !== null) {
      window.cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = null;
    }
    if (pendingFrameRef.current) {
      try {
        pendingFrameRef.current.close();
      } catch {
        // ignore
      }
      pendingFrameRef.current = null;
    }
    const dec = decoderRef.current;
    decoderRef.current = null;
    configBufRef.current = null;
    waitingKeyRef.current = true;
    if (dec && dec.state !== "closed") {
      try {
        dec.close();
      } catch {
        // ignore
      }
    }
  }, []);

  const disconnect = useCallback(() => {
    streamReadyRef.current = false;
    flushReadyWaiters(false);
    const ws = wsRef.current;
    wsRef.current = null;
    if (ws) {
      ws.onclose = null;
      ws.onerror = null;
      ws.onmessage = null;
      try {
        ws.close();
      } catch {
        // ignore
      }
    }
    cleanupDecoder();
    inputModeRef.current = null;
    pointerDownRef.current = null;
    setConnected(false);
    setConnecting(false);
    setActiveMode(null);
    setInputMode(null);
    setInputWarning(null);
    setFps(0);
  }, [cleanupDecoder, flushReadyWaiters]);

  const sendControl = useCallback((payload: Record<string, unknown>) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
    }
  }, []);

  const connect = useCallback(
    (presetOverride?: QualityPreset, forceSnapshot = false, displayOverride?: DisplayMode) => {
      disconnect();
      if (!adbFound || !hasDevice) {
        setStatusText("未检测到已就绪的 ADB 设备（USB 或局域网无线 ADB）。");
        return;
      }

      const qKey = presetOverride ?? quality;
      const dMode = displayOverride ?? displayMode;
      const q = QUALITY_CONFIG[qKey];
      const useSnapshot = forceSnapshot || !hasWebCodecs();
      const effectiveFps = dMode === "virtual" && qKey === "fast" ? 60 : q.maxFps;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const params = new URLSearchParams({
        mode: useSnapshot ? "snapshot" : "auto",
        display: useSnapshot ? "mirror" : dMode,
        virtual_res: q.virtualRes,
        start_app: dMode === "virtual" ? "com.droiddeck.launcher" : "",
        max_size: String(q.maxSize),
        max_fps: String(effectiveFps),
        bit_rate: String(q.bitRate),
        snap_fps: String(q.snapFps),
      });
      const wsUrl = `${proto}//${window.location.host}/local/remote/ws?${params.toString()}`;

      setConnecting(true);
      setStatusText(
        !hasWebCodecs()
          ? "当前浏览器非安全上下文/不支持 WebCodecs，使用兼容快照流连接中..."
          : dMode === "virtual" && !useSnapshot
            ? `正在启动 DroidDeck 独立虚拟屏 (${q.virtualRes})...`
            : "正在启动远控视频流..."
      );

      const ws = new WebSocket(wsUrl);
      ws.binaryType = "arraybuffer";
      wsRef.current = ws;

      ws.onopen = () => {
        setConnecting(false);
        setConnected(true);
        tsRef.current = 0;
        frameCountRef.current = 0;
      };

      ws.onmessage = (ev) => {
        if (typeof ev.data === "string") {
          try {
            const msg = JSON.parse(ev.data);
            if (msg.type === "meta") {
              setActiveMode(msg.mode === "h264" ? "h264" : "snapshot");
              const nextDisp: DisplayMode = msg.display_mode === "virtual" ? "virtual" : "mirror";
              setActiveDisplayMode(nextDisp);
              const nextInput: "uhid" | "adb" = msg.input_mode === "uhid" ? "uhid" : "adb";
              inputModeRef.current = nextInput;
              setInputMode(nextInput);
              if (nextInput === "uhid") setInputWarning(null);
              setResolution(`${msg.width}×${msg.height}`);
              const dispLabel = nextDisp === "virtual" ? "DroidDeck 虚拟屏 · " : "主屏镜像 · ";
              const extra = msg.note ? ` · ${msg.note}` : msg.scrcpy_version ? ` · scrcpy ${msg.scrcpy_version}` : "";
              const ctrlLabel = nextInput === "uhid" ? " · UHID 键鼠直连" : " · ADB 输入";
              setStatusText(`${dispLabel}${msg.mode === "h264" ? "H.264 硬件编码流" : "PNG 快照流"}${extra}${ctrlLabel}`);
              if (!streamReadyRef.current && settleTimerRef.current === null) {
                const settleMs = nextDisp === "virtual" ? 1300 : 300;
                settleTimerRef.current = window.setTimeout(() => {
                  settleTimerRef.current = null;
                  if (wsRef.current === ws && ws.readyState === WebSocket.OPEN) {
                    streamReadyRef.current = true;
                    flushReadyWaiters(true);
                  }
                }, settleMs);
              }
            } else if (msg.type === "input_warning") {
              setInputWarning(String(msg.message || ""));
            } else if (msg.type === "error") {
              setStatusText(`错误：${msg.message}`);
              flushReadyWaiters(false);
            } else if (msg.type === "warn") {
              setStatusText(`提示：${msg.message}`);
            }
          } catch {
            // ignore
          }
          return;
        }

        const buf = new Uint8Array(ev.data as ArrayBuffer);
        if (buf.length < 2) return;
        const flag = buf[0];
        const payload = buf.subarray(1);

        if (flag === FRAME_PNG_SNAPSHOT) {
          const blob = new Blob([payload], { type: "image/png" });
          const nextUrl = URL.createObjectURL(blob);
          if (snapUrlRef.current) URL.revokeObjectURL(snapUrlRef.current);
          snapUrlRef.current = nextUrl;
          setSnapshotSrc(nextUrl);
          frameCountRef.current += 1;
          return;
        }

        // H.264 WebCodecs path
        if (flag === FRAME_H264_CONFIG) {
          const existingDec = decoderRef.current;
          if (
            existingDec &&
            existingDec.state === "configured" &&
            bytesEqual(configBufRef.current, payload)
          ) {
            return;
          }
          const nextConfig = new Uint8Array(payload);
          const codec = extractAvcCodec(nextConfig);
          cleanupDecoder();
          configBufRef.current = nextConfig;
          waitingKeyRef.current = true;
          try {
            const dec = new VideoDecoder({
              output: (frame: VideoFrame) => {
                // Coalesce bursts to latest decoded frame and paint once per display vsync
                if (pendingFrameRef.current) {
                  try {
                    pendingFrameRef.current.close();
                  } catch {
                    // ignore
                  }
                }
                pendingFrameRef.current = frame;
                if (rafIdRef.current === null) {
                  rafIdRef.current = window.requestAnimationFrame(() => {
                    rafIdRef.current = null;
                    const f = pendingFrameRef.current;
                    pendingFrameRef.current = null;
                    if (!f) return;
                    const canvas = canvasRef.current;
                    if (canvas) {
                      if (canvas.width !== f.displayWidth || canvas.height !== f.displayHeight) {
                        canvas.width = f.displayWidth;
                        canvas.height = f.displayHeight;
                        ctxRef.current = null;
                        setResolution(`${f.displayWidth}×${f.displayHeight}`);
                      }
                      if (!ctxRef.current) {
                        ctxRef.current = canvas.getContext("2d", { alpha: false });
                      }
                      if (ctxRef.current) {
                        ctxRef.current.drawImage(f, 0, 0, canvas.width, canvas.height);
                      }
                    }
                    f.close();
                    frameCountRef.current += 1;
                  });
                }
              },
              error: (err: DOMException) => {
                setStatusText(`H.264 解码失败（${err.message}），正在自动降级为快照流...`);
                connect(qKey, true, "mirror");
              },
            });
            dec.configure({
              codec,
              optimizeForLatency: true,
              hardwareAcceleration: "prefer-hardware",
            });
            decoderRef.current = dec;
          } catch (err) {
            setStatusText(`WebCodecs 初始化失败（${String(err)}），正在降级为快照流...`);
            connect(qKey, true, "mirror");
          }
          return;
        }

        const dec = decoderRef.current;
        if (!dec || dec.state !== "configured") return;
        const isKey = flag === FRAME_H264_KEY;
        if (waitingKeyRef.current && !isKey) return;
        if (flag !== FRAME_H264_KEY && flag !== FRAME_H264_DELTA) return;

        let chunkData = payload;
        if (isKey && configBufRef.current) {
          const merged = new Uint8Array(configBufRef.current.length + payload.length);
          merged.set(configBufRef.current, 0);
          merged.set(payload, configBufRef.current.length);
          chunkData = merged;
        }

        tsRef.current += Math.round(1_000_000 / Math.max(1, effectiveFps));
        try {
          dec.decode(
            new EncodedVideoChunk({
              type: isKey ? "key" : "delta",
              timestamp: tsRef.current,
              data: chunkData,
            })
          );
          if (isKey) waitingKeyRef.current = false;
        } catch {
          waitingKeyRef.current = true;
        }
      };

      ws.onerror = () => {
        setStatusText("远控 WebSocket 连接异常。");
        flushReadyWaiters(false);
      };

      ws.onclose = () => {
        streamReadyRef.current = false;
        flushReadyWaiters(false);
        cleanupDecoder();
        inputModeRef.current = null;
        pointerDownRef.current = null;
        setConnected(false);
        setConnecting(false);
        setActiveMode(null);
        setInputMode(null);
        setFps(0);
      };
    },
    [adbFound, hasDevice, quality, displayMode, disconnect, cleanupDecoder, flushReadyWaiters]
  );

  useImperativeHandle(
    ref,
    () => ({
      isConnected: () =>
        streamReadyRef.current && wsRef.current !== null && wsRef.current.readyState === WebSocket.OPEN,
      ensureConnected: (timeoutMs = 8000) => {
        if (streamReadyRef.current && wsRef.current?.readyState === WebSocket.OPEN) {
          return Promise.resolve(true);
        }
        if (!adbFound || !hasDevice) {
          return Promise.resolve(false);
        }
        return new Promise<boolean>((resolve) => {
          let settled = false;
          const finish = (ok: boolean) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timer);
            resolve(ok);
          };
          const timer = window.setTimeout(() => {
            const idx = readyWaitersRef.current.indexOf(finish);
            if (idx >= 0) readyWaitersRef.current.splice(idx, 1);
            finish(false);
          }, timeoutMs);
          readyWaitersRef.current.push(finish);
          const curWs = wsRef.current;
          if (!curWs || (curWs.readyState !== WebSocket.CONNECTING && curWs.readyState !== WebSocket.OPEN)) {
            connect();
          }
        });
      },
    }),
    [adbFound, hasDevice, connect]
  );

  useEffect(() => {
    const timer = window.setInterval(() => {
      setFps(frameCountRef.current);
      frameCountRef.current = 0;
    }, 1000);
    return () => {
      window.clearInterval(timer);
      disconnect();
      if (snapUrlRef.current) URL.revokeObjectURL(snapUrlRef.current);
    };
  }, [disconnect]);

  const getNormalizedCoords = (e: React.PointerEvent<HTMLElement>) => {
    const el = e.currentTarget;
    const rect = el.getBoundingClientRect();
    let contentW = rect.width;
    let contentH = rect.height;
    let offsetX = 0;
    let offsetY = 0;

    // Account for `object-fit: contain` letterboxing if intrinsic ratio differs from element box
    let intrinsicW = 0;
    let intrinsicH = 0;
    if (el instanceof HTMLCanvasElement) {
      intrinsicW = el.width;
      intrinsicH = el.height;
    } else if (el instanceof HTMLImageElement) {
      intrinsicW = el.naturalWidth;
      intrinsicH = el.naturalHeight;
    }
    if (intrinsicW > 0 && intrinsicH > 0 && rect.width > 0 && rect.height > 0) {
      const boxRatio = rect.width / rect.height;
      const mediaRatio = intrinsicW / intrinsicH;
      if (Math.abs(boxRatio - mediaRatio) > 0.002) {
        if (mediaRatio > boxRatio) {
          contentW = rect.width;
          contentH = rect.width / mediaRatio;
          offsetY = (rect.height - contentH) / 2;
        } else {
          contentH = rect.height;
          contentW = rect.height * mediaRatio;
          offsetX = (rect.width - contentW) / 2;
        }
      }
    }

    const x = Math.max(0, Math.min(1, (e.clientX - rect.left - offsetX) / Math.max(1, contentW)));
    const y = Math.max(0, Math.min(1, (e.clientY - rect.top - offsetY) / Math.max(1, contentH)));
    return { x, y };
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLElement>) => {
    if (!connected) return;
    if (e.button !== 0 && e.button !== 1 && e.button !== 2) return;
    stageRef.current?.focus({ preventScroll: true });
    const { x, y } = getNormalizedCoords(e);
    const now = performance.now();
    if (inputModeRef.current === "uhid") {
      if (e.button === 1) {
        e.preventDefault();
        sendControl({ type: "pointer_down", x, y, button: 1 });
        return;
      }
      e.currentTarget.setPointerCapture?.(e.pointerId);
      pointerDownRef.current = { x, y, t: now, button: e.button, lastMoveT: now };
      sendControl({ type: "pointer_down", x, y, button: e.button });
      return;
    }
    if (e.button !== 0) return;
    e.currentTarget.setPointerCapture?.(e.pointerId);
    pointerDownRef.current = { x, y, t: now, button: 0, lastMoveT: now };
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLElement>) => {
    if (!connected || inputModeRef.current !== "uhid") return;
    const ws = wsRef.current;
    const start = pointerDownRef.current;
    const now = performance.now();
    if (start && (start.button === 0 || start.button === 2)) {
      if (now - start.lastMoveT < 14) return;
      if (ws && ws.bufferedAmount > 65536) return;
      start.lastMoveT = now;
      const { x, y } = getNormalizedCoords(e);
      sendControl({ type: "pointer_move", x, y, pressed: true, button: start.button });
      return;
    }
    // Live hover cursor sync (keeps DroidDeck/Android pointer aligned 1:1 with PC cursor)
    if (now - lastHoverTRef.current < 24) return;
    if (ws && ws.bufferedAmount > 32768) return;
    lastHoverTRef.current = now;
    const { x, y } = getNormalizedCoords(e);
    sendControl({ type: "pointer_move", x, y, pressed: false });
  };

  const handlePointerLeave = () => {
    if (!connected || inputModeRef.current !== "uhid") return;
    if (pointerDownRef.current) return;
    sendControl({ type: "pointer_leave" });
  };

  const handlePointerUp = (e: React.PointerEvent<HTMLElement>) => {
    const start = pointerDownRef.current;
    pointerDownRef.current = null;
    if (!connected || !start) return;
    const end = getNormalizedCoords(e);
    if (inputModeRef.current === "uhid") {
      sendControl({ type: "pointer_up", x: end.x, y: end.y });
      return;
    }
    const dist = Math.hypot(end.x - start.x, end.y - start.y);
    const dt = Math.round(performance.now() - start.t);
    if (dist < 0.012) {
      sendControl({ type: "tap", x: end.x, y: end.y });
    } else {
      sendControl({
        type: "swipe",
        x1: start.x,
        y1: start.y,
        x2: end.x,
        y2: end.y,
        duration_ms: Math.max(60, Math.min(dt, 2000)),
      });
    }
  };

  const handleWheel = (e: React.WheelEvent<HTMLElement>) => {
    if (!connected || inputModeRef.current !== "uhid") return;
    if (Math.abs(e.deltaY) < 1) return;
    const raw = Math.round(-e.deltaY / 40);
    const dy = raw === 0 ? (e.deltaY < 0 ? 1 : -1) : Math.max(-6, Math.min(6, raw));
    sendControl({ type: "wheel", dy });
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (!connected || !focused) return;
    if ((e.target as HTMLElement | null)?.tagName === "INPUT") return;
    if (inputModeRef.current === "uhid") {
      e.preventDefault();
      if (!e.repeat) {
        sendControl({ type: "key_down", code: e.code });
      }
      return;
    }
    const mapped = SPECIAL_KEY_MAP[e.key];
    if (mapped) {
      e.preventDefault();
      sendControl({ type: "key", keycode: mapped });
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const code = e.key.charCodeAt(0);
      if (code >= 32 && code < 127) {
        e.preventDefault();
        sendControl({ type: "text", text: e.key });
      }
    }
  };

  const handleKeyUp = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (!connected || inputModeRef.current !== "uhid") return;
    if ((e.target as HTMLElement | null)?.tagName === "INPUT") return;
    e.preventDefault();
    sendControl({ type: "key_up", code: e.code });
  };

  useEffect(() => {
    onConnectionChange?.(connected);
  }, [connected, onConnectionChange]);

  const handleSendText = () => {
    const val = textInput;
    if (!val) return;
    sendControl({ type: "text", text: val });
    setTextInput("");
  };

  const handleSaveScreenshot = () => {
    const now = new Date();
    const pad = (n: number) => String(n).padStart(2, "0");
    const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
    const filename = `droiddeck-${activeDisplayMode}-${stamp}.png`;

    if (activeMode === "snapshot" && snapUrlRef.current) {
      const a = document.createElement("a");
      a.href = snapUrlRef.current;
      a.download = filename;
      a.click();
      return;
    }

    const canvas = canvasRef.current;
    if (!canvas || canvas.width <= 0 || canvas.height <= 0) return;
    canvas.toBlob((blob) => {
      if (!blob) return;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }, "image/png");
  };

  const showAndroidNav = connected && (activeDisplayMode === "mirror" || inputMode === "adb");

  return (
    <div className={`remote-panel ${compact ? "remote-panel-compact" : ""}`}>
      <div className="toolbar">
        <div className="row gap-xs flex-wrap">
          {connected || connecting ? (
            <button className="btn btn-xs btn-danger" onClick={disconnect}>
              断开画面
            </button>
          ) : (
            <button
              className="btn btn-xs btn-primary"
              disabled={!adbFound || !hasDevice}
              onClick={() => connect()}
            >
              ▶ 连接画面
            </button>
          )}
          <select
            className="select select-xs"
            value={displayMode}
            title="切换 DroidDeck 独立虚拟屏（16:9 无挖孔）或手机主屏镜像"
            onChange={(e) => {
              const nextDisp = e.target.value as DisplayMode;
              setDisplayMode(nextDisp);
              if (connected) connect(quality, false, nextDisp);
            }}
          >
            <option value="virtual">DroidDeck 虚拟屏 (16:9)</option>
            <option value="mirror">手机主屏镜像</option>
          </select>
          <select
            className="select select-xs"
            value={quality}
            onChange={(e) => {
              const next = e.target.value as QualityPreset;
              setQuality(next);
              if (connected) connect(next, false, displayMode);
            }}
          >
            {(Object.keys(QUALITY_CONFIG) as QualityPreset[]).map((k) => (
              <option key={k} value={k}>
                {displayMode === "virtual" ? QUALITY_CONFIG[k].virtualLabel : QUALITY_CONFIG[k].mirrorLabel}
              </option>
            ))}
          </select>
          <span className="muted-inline mono">
            {connected
              ? `${resolution} · ${activeMode === "h264" && fps === 0 ? "静止 (H.264)" : `${fps} fps`}`
              : ""}
          </span>
        </div>

        <div className="row gap-xs flex-wrap">
          {connected && activeDisplayMode === "virtual" && inputMode === "uhid" && (
            <button
              className="btn btn-xs btn-secondary"
              title="将 DroidDeck 拉起到当前独立虚拟屏（若之前在主屏已启动旧比例桌面，可在虚拟屏内重启一次桌面以铺满 16:9）"
              onClick={() => sendControl({ type: "start_app", package: "com.droiddeck.launcher" })}
            >
              拉起 DroidDeck
            </button>
          )}
          {showAndroidNav && (
            <>
              <button className="btn btn-xs btn-secondary" onClick={() => sendControl({ type: "key", keycode: "back" })}>
                返回
              </button>
              <button className="btn btn-xs btn-secondary" onClick={() => sendControl({ type: "key", keycode: "home" })}>
                主页
              </button>
              <button className="btn btn-xs btn-secondary" onClick={() => sendControl({ type: "key", keycode: "recents" })}>
                多任务
              </button>
            </>
          )}
          <button
            className="btn btn-xs btn-secondary"
            disabled={!connected}
            title="直接导出当前远控画面为 PNG 图片"
            onClick={handleSaveScreenshot}
          >
            保存截图
          </button>
        </div>
      </div>

      <div className="subbar row justify-between gap-sm">
        <span>{statusText}</span>
        {connected && inputMode === "adb" && (
          <div className="row gap-xs">
            <input
              className="input input-xs"
              placeholder="发送 ASCII 文本..."
              value={textInput}
              onChange={(e) => setTextInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") handleSendText();
              }}
            />
            <button className="btn btn-xs btn-secondary" onClick={handleSendText}>
              发送
            </button>
          </div>
        )}
      </div>

      {inputWarning && (
        <div className="remote-warning-banner row justify-between gap-sm">
          <span>⚠ {inputWarning}</span>
          <button className="btn btn-xs btn-secondary" onClick={() => setInputWarning(null)}>
            关闭
          </button>
        </div>
      )}

      <div
        ref={stageRef}
        className={`remote-stage ${focused ? "remote-stage-focused" : ""}`}
        tabIndex={0}
        onFocus={() => setFocused(true)}
        onBlur={() => {
          setFocused(false);
          if (inputModeRef.current === "uhid") {
            sendControl({ type: "release_all" });
          }
        }}
        onKeyDown={handleKeyDown}
        onKeyUp={handleKeyUp}
        onContextMenu={(e) => e.preventDefault()}
        title={
          inputMode === "uhid"
            ? "点击画面即可实时操控：左键点击/拖拽、右键菜单、中键点击、滚轮滚动、全键盘按下/长按（UHID 低延迟免权限）"
            : "点击画面即可操控与捕获键盘（支持方向键、Enter、Esc、Backspace 与 ASCII 输入）"
        }
      >
        {activeMode === "snapshot" && snapshotSrc ? (
          <img
            ref={imgRef}
            className="remote-surface"
            src={snapshotSrc}
            alt="Remote screen"
            draggable={false}
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerCancel={handlePointerUp}
            onWheel={handleWheel}
          />
        ) : (
          <canvas
            ref={canvasRef}
            className={`remote-surface ${connected && activeMode === "h264" ? "" : "hidden"}`}
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerCancel={handlePointerUp}
            onPointerLeave={handlePointerLeave}
            onWheel={handleWheel}
          />
        )}

        {!connected && !connecting && (
          <div className="empty-state">
            <p>支持鼠标实时点击/拖拽/滚轮与全键盘长按（聚焦画面后直接键入）。</p>
            <p className="muted-text">
              默认以 <strong>DroidDeck 独立虚拟屏 (16:9)</strong> 连接：无挖孔、无旋转偏移、手机物理屏可独立息屏，
              UHID 键鼠独占绑定虚拟屏（无需开启 HyperOS 安全调试）；亦可一键切回「手机主屏镜像」。
            </p>
          </div>
        )}
      </div>
    </div>
  );
});
