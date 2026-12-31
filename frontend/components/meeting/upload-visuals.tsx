"use client";

import { Check, CheckCircle2 } from "lucide-react";
import { cn } from "@/lib/utils";

export const WAVEFORM_BARS = [
  24, 42, 68, 36, 82, 54, 92, 46, 74, 30, 62, 88, 48, 70, 38, 84, 58, 96, 44,
  72, 34, 66, 50, 78, 40, 60, 28, 46,
];

export function ProgressRing({
  percent,
  stage,
}: {
  percent: number;
  stage: "preparing" | "uploading" | "done";
}) {
  const size = 84;
  const stroke = 6;
  const radius = (size - stroke) / 2;
  const circumference = 2 * Math.PI * radius;
  const clamped = Math.max(0, Math.min(100, percent));
  const dashOffset = circumference - (clamped / 100) * circumference;
  const isDone = stage === "done";

  return (
    <div className="relative flex h-[84px] w-[84px] shrink-0 items-center justify-center">
      {!isDone && (
        <span
          className="absolute inset-1 rounded-full bg-accent/15 blur-md"
          aria-hidden="true"
        />
      )}
      <svg
        width={size}
        height={size}
        viewBox={`0 0 ${size} ${size}`}
        className="-rotate-90"
        aria-hidden="true"
      >
        <defs>
          <linearGradient id="uploadRingGradient" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stopColor={isDone ? "#34d399" : "#fb923c"} />
            <stop offset="55%" stopColor={isDone ? "#10b981" : "#f97316"} />
            <stop offset="100%" stopColor={isDone ? "#059669" : "#ea580c"} />
          </linearGradient>
        </defs>
        <circle
          cx={size / 2}
          cy={size / 2}
          r={radius}
          fill="none"
          stroke="currentColor"
          strokeWidth={stroke}
          className="text-border/80"
        />
        <circle
          cx={size / 2}
          cy={size / 2}
          r={radius}
          fill="none"
          stroke="url(#uploadRingGradient)"
          strokeWidth={stroke}
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={dashOffset}
          className="transition-[stroke-dashoffset] duration-300 ease-out"
        />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        {isDone ? (
          <CheckCircle2 className="h-7 w-7 text-emerald-500 animate-in zoom-in duration-300" />
        ) : (
          <>
            <span className="text-lg font-bold leading-none tabular-nums text-foreground">
              {Math.round(clamped)}
              <span className="text-[11px] font-medium text-text-tertiary">%</span>
            </span>
            <span className="mt-0.5 text-[9px] font-semibold uppercase tracking-wider text-text-tertiary">
              {stage === "preparing" ? "prep" : "sent"}
            </span>
          </>
        )}
      </div>
    </div>
  );
}

export function SpeedSparkline({
  samples,
  activePercent,
}: {
  samples: number[];
  activePercent: number;
}) {
  const width = 320;
  const height = 56;
  const padX = 4;
  const padY = 6;

  const series = samples.length >= 2 ? samples : [0, Math.max(0.2, activePercent / 100)];
  const maxVal = Math.max(...series, 1);

  const coords = series.map((val, idx) => {
    const x = padX + (idx / Math.max(1, series.length - 1)) * (width - padX * 2);
    const y = height - padY - (val / maxVal) * (height - padY * 2);
    return { x, y };
  });

  const linePath = coords
    .map((p, i) => `${i === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
    .join(" ");
  const areaPath = `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${height - padY} L ${coords[0].x.toFixed(1)} ${height - padY} Z`;
  const lastPoint = coords[coords.length - 1];

  return (
    <svg
      viewBox={`0 0 ${width} ${height}`}
      className="h-14 w-full overflow-visible"
      preserveAspectRatio="none"
      aria-label="Live upload throughput graph"
    >
      <defs>
        <linearGradient id="speedAreaGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#f97316" stopOpacity="0.35" />
          <stop offset="100%" stopColor="#f97316" stopOpacity="0.02" />
        </linearGradient>
      </defs>
      {[0.25, 0.5, 0.75].map((ratio) => {
        const y = padY + ratio * (height - padY * 2);
        return (
          <line
            key={ratio}
            x1={padX}
            y1={y}
            x2={width - padX}
            y2={y}
            stroke="currentColor"
            strokeDasharray="3 4"
            className="text-border/70"
            strokeWidth="1"
          />
        );
      })}
      <path d={areaPath} fill="url(#speedAreaGrad)" />
      <path
        d={linePath}
        fill="none"
        stroke="#f97316"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx={lastPoint.x} cy={lastPoint.y} r="5" fill="#f97316" opacity="0.25" />
      <circle cx={lastPoint.x} cy={lastPoint.y} r="2.75" fill="#fb923c" />
    </svg>
  );
}

export function ExtractionWaveform({ percent }: { percent: number }) {
  const filledCount = Math.round((Math.max(0, Math.min(100, percent)) / 100) * WAVEFORM_BARS.length);

  return (
    <div
      className="flex h-14 w-full items-end justify-between gap-[3px] px-1"
      aria-label="Audio extraction waveform progress"
    >
      {WAVEFORM_BARS.map((barHeight, idx) => {
        const isFilled = idx < filledCount;
        const isLeading = idx === filledCount;
        return (
          <span
            key={idx}
            className={cn(
              "w-full rounded-full transition-all duration-300",
              isFilled
                ? "bg-gradient-to-t from-accent-strong to-orange-400"
                : isLeading
                  ? "bg-accent/70 animate-pulse"
                  : "bg-border/70"
            )}
            style={{
              height: `${Math.max(18, barHeight)}%`,
              opacity: isFilled ? 1 : isLeading ? 0.9 : 0.45,
            }}
          />
        );
      })}
    </div>
  );
}

export function StageStepper({
  stage,
  skippedExtract,
}: {
  stage: "preparing" | "uploading" | "done";
  skippedExtract: boolean;
}) {
  const steps = [
    {
      id: "extract",
      label: skippedExtract ? "Video kept" : "Extract audio",
      state:
        stage === "preparing"
          ? "active"
          : stage === "uploading" || stage === "done"
            ? "done"
            : "pending",
    },
    {
      id: "upload",
      label: "Upload",
      state:
        stage === "uploading" ? "active" : stage === "done" ? "done" : "pending",
    },
    {
      id: "launch",
      label: "Launch AI",
      state: stage === "done" ? "done" : "pending",
    },
  ] as const;

  return (
    <div className="grid grid-cols-3 gap-2">
      {steps.map((step, idx) => (
        <div key={step.id} className="flex items-center gap-2 min-w-0">
          <div
            className={cn(
              "flex h-5 w-5 shrink-0 items-center justify-center rounded-full border text-[10px] font-semibold transition-colors",
              step.state === "done" &&
                "border-emerald-500/60 bg-emerald-500/15 text-emerald-400",
              step.state === "active" &&
                "border-accent bg-accent/20 text-accent shadow-[0_0_10px_rgba(249,115,22,0.45)]",
              step.state === "pending" &&
                "border-border bg-surface text-text-tertiary"
            )}
          >
            {step.state === "done" ? (
              <Check className="h-3 w-3" />
            ) : (
              <span>{idx + 1}</span>
            )}
          </div>
          <span
            className={cn(
              "truncate text-[11px] font-medium",
              step.state === "active"
                ? "text-foreground"
                : step.state === "done"
                  ? "text-text-secondary"
                  : "text-text-tertiary"
            )}
          >
            {step.label}
          </span>
        </div>
      ))}
    </div>
  );
}
