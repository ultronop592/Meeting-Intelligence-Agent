"use client";

import { CheckCircle2 } from "lucide-react";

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
