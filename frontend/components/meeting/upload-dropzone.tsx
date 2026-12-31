"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  FileAudio,
  Film,
  Sparkles,
  UploadCloud,
  X,
  Zap,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { toUserErrorMessage } from "@/lib/api/client";
import type { PrepareStage } from "@/lib/audio-extractor";
import {
  ExtractionWaveform,
  ProgressRing,
  SpeedSparkline,
  StageStepper,
  WAVEFORM_BARS,
} from "./upload-visuals";

export type UploadDropzoneOptions = {
  keepOriginalVideo: boolean;
  onStageChange: (stage: PrepareStage) => void;
  onPrepProgress: (percent: number) => void;
};

type UploadDropzoneProps = {
  onUpload: (
    file: File,
    onProgress: (percent: number) => void,
    signal?: AbortSignal,
    options?: UploadDropzoneOptions
  ) => Promise<unknown>;
  disabled?: boolean;
  maxSizeMb?: number;
};

const ACCEPTED_EXTENSIONS = [
  ".mp3",
  ".wav",
  ".m4a",
  ".flac",
  ".aac",
  ".ogg",
  ".webm",
  ".mp4",
  ".mp.4",
];

const FORMAT_PILLS = ["MP4", "WEBM", "MP3", "WAV", "M4A", "FLAC", "AAC", "OGG"];

const VIDEO_EXTENSIONS = [".mp4", ".mp.4", ".webm"];

function formatDuration(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

function formatEta(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return "--";
  if (seconds < 1) return "< 1s";
  if (seconds < 60) return `${Math.ceil(seconds)}s`;
  const mins = Math.floor(seconds / 60);
  const rem = Math.ceil(seconds % 60);
  return `${mins}m ${rem}s`;
}

function isVideoFile(name: string | null): boolean {
  if (!name) return false;
  const lower = name.toLowerCase();
  return VIDEO_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

export function UploadDropzone({
  onUpload,
  disabled,
  maxSizeMb = 1024,
}: UploadDropzoneProps) {
  const [isDragging, setIsDragging] = useState(false);
  const [progress, setProgress] = useState(0);
  const [prepProgress, setPrepProgress] = useState(0);
  const [stage, setStage] = useState<"idle" | "preparing" | "uploading" | "done">("idle");
  const [keepOriginalVideo, setKeepOriginalVideo] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [selectedFileName, setSelectedFileName] = useState<string | null>(null);
  const [selectedFileSizeMb, setSelectedFileSizeMb] = useState<number | null>(null);
  const [isCancelled, setIsCancelled] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [speedSamples, setSpeedSamples] = useState<number[]>([]);
  const [currentSpeedMbps, setCurrentSpeedMbps] = useState<number>(0);

  const inputRef = useRef<HTMLInputElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const startedAtRef = useRef<number>(0);
  const lastSampleRef = useRef<{ time: number; percent: number } | null>(null);

  const isBusy = stage === "preparing" || stage === "uploading" || (progress > 0 && progress < 100);
  const showActiveConsole = stage !== "idle";
  const maxBytes = maxSizeMb * 1024 * 1024;
  const activePercent = stage === "preparing" ? prepProgress : stage === "done" ? 100 : progress;
  const selectedIsVideo = isVideoFile(selectedFileName);

  useEffect(() => {
    if (!isBusy) return;
    const timer = window.setInterval(() => {
      if (startedAtRef.current > 0) {
        setElapsedSec((Date.now() - startedAtRef.current) / 1000);
      }
    }, 250);
    return () => window.clearInterval(timer);
  }, [isBusy]);

  const estimatedEtaSec = useMemo(() => {
    if (stage === "uploading" && currentSpeedMbps > 0 && selectedFileSizeMb) {
      const remainingMb = Math.max(0, selectedFileSizeMb * (1 - progress / 100));
      return remainingMb / currentSpeedMbps;
    }
    if (stage === "preparing" && prepProgress > 4 && elapsedSec > 1) {
      const rate = prepProgress / elapsedSec;
      return (100 - prepProgress) / rate;
    }
    return null;
  }, [stage, currentSpeedMbps, selectedFileSizeMb, progress, prepProgress, elapsedSec]);

  const progressHeading = useMemo(() => {
    if (stage === "done") return "Ready — launching AI pipeline";
    if (stage === "preparing") return "Extracting speech audio";
    if (stage === "uploading") return "Uploading to workspace";
    if (disabled) return "Upload in progress";
    return "Drop your meeting recording";
  }, [stage, disabled]);

  const progressSubtext = useMemo(() => {
    if (stage === "done") return "Redirecting to live multi-agent tracker...";
    if (stage === "preparing") {
      return "Converting video to lightweight 16 kHz speech MP3 in browser";
    }
    if (stage === "uploading") {
      return "Streaming securely with resumable chunk recovery";
    }
    return "Drag & drop a video or audio file, or browse from your device";
  }, [stage]);

  const validateFile = (file: File) => {
    const lowerName = file.name.toLowerCase();
    const isSupported = ACCEPTED_EXTENSIONS.some((ext) => lowerName.endsWith(ext));
    if (!isSupported) {
      return "Unsupported file type. Please upload MP3, WAV, M4A, FLAC, AAC, OGG, WEBM, or MP4.";
    }

    if (file.size > maxBytes) {
      return `File is too large. Maximum allowed size is ${maxSizeMb} MB (1 GB).`;
    }

    return null;
  };

  const resetTelemetry = () => {
    setProgress(0);
    setPrepProgress(0);
    setElapsedSec(0);
    setSpeedSamples([]);
    setCurrentSpeedMbps(0);
    startedAtRef.current = 0;
    lastSampleRef.current = null;
  };

  const triggerUpload = async (file: File) => {
    if (disabled || isBusy) return;

    const validationError = validateFile(file);
    if (validationError) {
      setErrorText(validationError);
      return;
    }

    const sizeMb = Number((file.size / (1024 * 1024)).toFixed(2));
    setErrorText(null);
    setIsCancelled(false);
    setSelectedFileName(file.name);
    setSelectedFileSizeMb(sizeMb);
    resetTelemetry();
    startedAtRef.current = Date.now();
    lastSampleRef.current = { time: Date.now(), percent: 0 };
    setStage(isVideoFile(file.name) && !keepOriginalVideo ? "preparing" : "uploading");
    abortRef.current = new AbortController();

    try {
      await onUpload(
        file,
        (percent) => {
          setStage("uploading");
          setProgress(percent);
          const now = Date.now();
          const prev = lastSampleRef.current;
          if (prev && now - prev.time >= 180 && percent >= prev.percent) {
            const deltaSec = (now - prev.time) / 1000;
            const deltaMb = ((percent - prev.percent) / 100) * sizeMb;
            const speed = Math.max(0.05, Number((deltaMb / deltaSec).toFixed(2)));
            setCurrentSpeedMbps(speed);
            setSpeedSamples((existing) => [...existing.slice(-23), speed]);
            lastSampleRef.current = { time: now, percent };
          }
        },
        abortRef.current.signal,
        {
          keepOriginalVideo,
          onStageChange: (nextStage) => {
            setStage(nextStage);
            if (nextStage === "uploading") {
              lastSampleRef.current = { time: Date.now(), percent: 0 };
            }
          },
          onPrepProgress: (percent) => setPrepProgress(percent),
        }
      );
      setStage("done");
      setProgress(100);
      window.setTimeout(() => {
        resetTelemetry();
        setStage("idle");
      }, 1200);
    } catch (error) {
      resetTelemetry();
      setStage("idle");
      if (error instanceof DOMException && error.name === "AbortError") {
        setIsCancelled(true);
        setErrorText("Upload canceled. You can pick another file anytime.");
      } else {
        setErrorText(toUserErrorMessage(error));
      }
    } finally {
      abortRef.current = null;
    }
  };

  const cancelUpload = () => {
    abortRef.current?.abort();
  };

  const onSelectFile = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (file) {
      await triggerUpload(file);
    }
    event.target.value = "";
  };

  const handleDrop = async (event: React.DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setIsDragging(false);
    const file = event.dataTransfer.files?.[0];
    if (file) {
      await triggerUpload(file);
    }
  };

  return (
    <div
      className={cn(
        "relative overflow-hidden rounded-[18px] border p-5 transition-all duration-300",
        showActiveConsole
          ? "border-accent/40 bg-surface-2 shadow-[0_0_32px_-12px_rgba(249,115,22,0.35)]"
          : isDragging
            ? "border-dashed border-accent bg-accent/5 shadow-[0_0_36px_-10px_rgba(249,115,22,0.45)]"
            : "border-dashed border-border bg-surface-2 hover:border-accent/60"
      )}
      onDragOver={(event) => {
        event.preventDefault();
        if (!disabled && !isBusy) setIsDragging(true);
      }}
      onDragLeave={() => setIsDragging(false)}
      onDrop={handleDrop}
    >
      {/* Subtle ambient glow backdrop */}
      <div
        className={cn(
          "pointer-events-none absolute -top-20 -right-20 h-48 w-48 rounded-full blur-3xl transition-opacity duration-500",
          showActiveConsole || isDragging
            ? "bg-accent/20 opacity-100"
            : "bg-accent/10 opacity-40"
        )}
        aria-hidden="true"
      />

      {showActiveConsole ? (
        /* ============================ ACTIVE 2D STUDIO CONSOLE ============================ */
        <div className="relative z-10 flex flex-col gap-4">
          {/* Top header: radial ring + status + cancel */}
          <div className="flex items-center gap-4">
            <ProgressRing
              percent={activePercent}
              stage={stage === "done" ? "done" : stage === "preparing" ? "preparing" : "uploading"}
            />

            <div className="min-w-0 flex-1">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span
                      className={cn(
                        "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider",
                        stage === "done"
                          ? "bg-emerald-500/15 text-emerald-400"
                          : "bg-accent/15 text-accent"
                      )}
                    >
                      <span
                        className={cn(
                          "h-1.5 w-1.5 rounded-full",
                          stage === "done" ? "bg-emerald-400" : "bg-accent animate-pulse"
                        )}
                      />
                      {stage === "done"
                        ? "Complete"
                        : stage === "preparing"
                          ? "Step 1 · Prep"
                          : "Step 2 · Upload"}
                    </span>
                    <span className="inline-flex items-center gap-1 rounded-full border border-border bg-surface px-2 py-0.5 text-[10px] font-medium text-text-secondary">
                      {selectedIsVideo ? (
                        <Film className="h-2.5 w-2.5 text-accent" />
                      ) : (
                        <FileAudio className="h-2.5 w-2.5 text-accent" />
                      )}
                      {selectedIsVideo ? "VIDEO" : "AUDIO"}
                    </span>
                  </div>
                  <p className="mt-1.5 text-sm font-semibold text-foreground">
                    {progressHeading}
                  </p>
                  <p className="truncate text-xs text-text-tertiary">{progressSubtext}</p>
                </div>

                {stage !== "done" && (
                  <button
                    type="button"
                    onClick={cancelUpload}
                    aria-label="Cancel upload"
                    className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg border border-border bg-surface px-2.5 text-xs font-medium text-text-secondary transition-colors hover:border-danger/50 hover:bg-danger/10 hover:text-danger"
                  >
                    <X className="h-3.5 w-3.5" />
                    <span className="hidden sm:inline">Cancel</span>
                  </button>
                )}
              </div>

              {selectedFileName && (
                <p className="mt-1.5 truncate text-[11px] text-text-secondary">
                  <span className="font-medium text-foreground">{selectedFileName}</span>
                  {selectedFileSizeMb !== null ? ` · ${selectedFileSizeMb} MB` : ""}
                </p>
              )}
            </div>
          </div>

          {/* 3-Step Stage Stepper */}
          <div className="rounded-xl border border-border bg-surface/80 px-3 py-2.5">
            <StageStepper
              stage={stage === "done" ? "done" : stage === "preparing" ? "preparing" : "uploading"}
              skippedExtract={keepOriginalVideo || !selectedIsVideo}
            />
          </div>

          {/* 2D Live Visualization Panel (Waveform for prep / Sparkline for upload) */}
          <div className="rounded-xl border border-border bg-surface/80 p-3">
            <div className="mb-1.5 flex items-center justify-between">
              <span className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-text-tertiary">
                <Zap className="h-3 w-3 text-accent" />
                {stage === "preparing"
                  ? "Acoustic Track Extraction"
                  : "Live Transfer Throughput"}
              </span>
              <span className="text-[11px] font-semibold tabular-nums text-foreground">
                {stage === "preparing"
                  ? `${prepProgress}% extracted`
                  : currentSpeedMbps > 0
                    ? `${currentSpeedMbps.toFixed(2)} MB/s`
                    : "Measuring..."}
              </span>
            </div>

            {stage === "preparing" ? (
              <ExtractionWaveform percent={prepProgress} />
            ) : (
              <SpeedSparkline samples={speedSamples} activePercent={activePercent} />
            )}

            {/* Slim shimmer progress bar */}
            <div className="relative mt-2.5 h-1.5 w-full overflow-hidden rounded-full bg-surface-3">
              <div
                className={cn(
                  "h-full rounded-full transition-all duration-300 ease-out",
                  stage === "done"
                    ? "bg-emerald-500"
                    : "bg-gradient-to-r from-accent-strong via-accent to-orange-400"
                )}
                style={{ width: `${activePercent}%` }}
              />
              {stage !== "done" && (
                <div
                  className="pointer-events-none absolute inset-y-0 w-1/3 bg-gradient-to-r from-transparent via-white/30 to-transparent"
                  style={{ animation: "beam-slide 1.8s ease-in-out infinite" }}
                />
              )}
            </div>
          </div>

          {/* Live Telemetry Chips */}
          <div className="grid grid-cols-3 gap-2">
            <div className="rounded-lg border border-border bg-surface/70 px-2.5 py-2">
              <p className="text-[10px] font-medium uppercase tracking-wider text-text-tertiary">
                Elapsed
              </p>
              <p className="mt-0.5 text-xs font-semibold tabular-nums text-foreground">
                {formatDuration(elapsedSec)}
              </p>
            </div>
            <div className="rounded-lg border border-border bg-surface/70 px-2.5 py-2">
              <p className="text-[10px] font-medium uppercase tracking-wider text-text-tertiary">
                {stage === "preparing" ? "Mode" : "Speed"}
              </p>
              <p className="mt-0.5 truncate text-xs font-semibold tabular-nums text-foreground">
                {stage === "preparing"
                  ? "32k MP3"
                  : currentSpeedMbps > 0
                    ? `${currentSpeedMbps.toFixed(1)} MB/s`
                    : "--"}
              </p>
            </div>
            <div className="rounded-lg border border-border bg-surface/70 px-2.5 py-2">
              <p className="text-[10px] font-medium uppercase tracking-wider text-text-tertiary">
                ETA
              </p>
              <p className="mt-0.5 text-xs font-semibold tabular-nums text-foreground">
                {stage === "done" ? "Done" : formatEta(estimatedEtaSec)}
              </p>
            </div>
          </div>
        </div>
      ) : (
        /* ============================ IDLE STUDIO DROPZONE ============================ */
        <div className="relative z-10 flex flex-col gap-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex items-center gap-3.5">
              <div
                className={cn(
                  "relative flex h-12 w-12 shrink-0 items-center justify-center rounded-2xl border transition-all duration-300",
                  isDragging
                    ? "border-accent bg-accent/20 text-accent scale-105"
                    : "border-accent/25 bg-accent/10 text-accent"
                )}
              >
                <UploadCloud className="h-5 w-5" />
                {isDragging && (
                  <span
                    className="absolute inset-0 rounded-2xl border border-accent/60"
                    style={{ animation: "radar-ripple 1.2s ease-out infinite" }}
                  />
                )}
              </div>
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <p className="text-sm font-semibold text-foreground">{progressHeading}</p>
                  <span className="inline-flex items-center gap-1 rounded-full border border-border bg-surface px-2 py-0.5 text-[10px] font-medium text-text-secondary">
                    <Sparkles className="h-2.5 w-2.5 text-accent" />
                    Up to {maxSizeMb >= 1024 ? "1 GB" : `${maxSizeMb} MB`}
                  </span>
                </div>
                <p className="mt-0.5 text-xs text-text-tertiary">{progressSubtext}</p>
              </div>
            </div>

            <Button
              size="sm"
              disabled={disabled || isBusy}
              onClick={() => inputRef.current?.click()}
              className="shrink-0 bg-accent text-white hover:bg-accent-strong"
            >
              Choose file
            </Button>
          </div>

          {/* Subtle decorative 2D acoustic strip */}
          <div
            className="flex h-7 items-end justify-between gap-[3px] rounded-xl border border-border/70 bg-surface/60 px-3 py-1.5"
            aria-hidden="true"
          >
            {WAVEFORM_BARS.map((h, i) => (
              <span
                key={i}
                className={cn(
                  "w-full rounded-full transition-all duration-300",
                  isDragging ? "bg-accent/70" : "bg-text-tertiary/25"
                )}
                style={{ height: `${Math.max(20, Math.round(h * 0.9))}%` }}
              />
            ))}
          </div>

          {/* Format pills + smart compression toggle */}
          <div className="flex flex-col gap-3 pt-0.5 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex flex-wrap items-center gap-1.5">
              {FORMAT_PILLS.map((fmt) => (
                <span
                  key={fmt}
                  className="rounded-md border border-border bg-surface px-1.5 py-0.5 text-[10px] font-semibold tracking-wide text-text-tertiary"
                >
                  {fmt}
                </span>
              ))}
            </div>

            <button
              type="button"
              role="switch"
              aria-checked={keepOriginalVideo}
              disabled={disabled || isBusy}
              onClick={() => setKeepOriginalVideo((v) => !v)}
              className="flex items-center gap-2 self-start text-left text-xs text-text-secondary transition-colors hover:text-foreground disabled:opacity-50 sm:self-auto"
            >
              <span
                className={cn(
                  "relative inline-flex h-4 w-7 shrink-0 items-center rounded-full border transition-colors",
                  keepOriginalVideo
                    ? "border-accent bg-accent"
                    : "border-border bg-surface"
                )}
              >
                <span
                  className={cn(
                    "inline-block h-3 w-3 rounded-full bg-white shadow transition-transform",
                    keepOriginalVideo ? "translate-x-3.5" : "translate-x-0.5"
                  )}
                />
              </span>
              <span>Keep original video</span>
            </button>
          </div>
        </div>
      )}

      {errorText ? (
        <div
          className={cn(
            "relative z-10 mt-3 flex items-center gap-2 rounded-xl border px-3 py-2 text-xs",
            isCancelled
              ? "border-border bg-surface text-text-secondary"
              : "border-danger/40 bg-danger/10 text-danger"
          )}
        >
          <AlertCircle className="h-3.5 w-3.5 shrink-0" />
          <span className="flex-1">{errorText}</span>
          <button
            type="button"
            onClick={() => setErrorText(null)}
            aria-label="Dismiss message"
            className="text-current opacity-70 hover:opacity-100"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      ) : null}

      <input
        ref={inputRef}
        type="file"
        accept=".mp3,.wav,.m4a,.flac,.aac,.ogg,.webm,.mp4,.mp.4"
        className="hidden"
        onChange={onSelectFile}
      />
    </div>
  );
}
