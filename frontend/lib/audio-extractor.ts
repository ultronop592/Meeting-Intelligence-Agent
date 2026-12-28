/**
 * Browser-side audio extraction for video files using ffmpeg.wasm + WORKERFS.
 *
 * Lazily loads @ffmpeg/ffmpeg and @ffmpeg/util only when a video file is selected
 * and "Keep original video" is off, extracting a mono 16 kHz 32 kbps MP3 so
 * multi-hundred-MB videos shrink to ~15 MB/hour before hitting any upload path.
 */

const VIDEO_EXTENSIONS = [".mp4", ".mp.4", ".mov", ".mkv", ".avi"];
const FFMPEG_CORE_BASE_URL = "https://unpkg.com/@ffmpeg/core@0.12.6/dist/umd";

export type PrepareStage = "preparing" | "uploading";

export type PrepareUploadOptions = {
  keepOriginalVideo?: boolean;
  onStageChange?: (stage: PrepareStage) => void;
  onPrepProgress?: (percent: number) => void;
  signal?: AbortSignal;
};

export type PrepareUploadResult = {
  file: File;
  extracted: boolean;
  prepSeconds: number;
};

export function isVideoFile(file: File): boolean {
  const mime = (file.type || "").toLowerCase();
  if (mime.startsWith("video/")) {
    return true;
  }
  const lowerName = file.name.toLowerCase();
  if (VIDEO_EXTENSIONS.some((ext) => lowerName.endsWith(ext))) {
    return true;
  }
  if (lowerName.endsWith(".webm") && !mime.startsWith("audio/")) {
    return true;
  }
  return false;
}

function replaceExtensionWithMp3(filename: string): string {
  const lower = filename.toLowerCase();
  if (lower.endsWith(".mp.4")) {
    return `${filename.slice(0, -5)}.mp3`;
  }
  const lastDot = filename.lastIndexOf(".");
  if (lastDot > 0) {
    return `${filename.slice(0, lastDot)}.mp3`;
  }
  return `${filename}.mp3`;
}

export async function extractSpeechMp3FromVideo(
  file: File,
  options?: {
    onProgress?: (percent: number) => void;
    signal?: AbortSignal;
  }
): Promise<File> {
  const { onProgress, signal } = options ?? {};

  if (signal?.aborted) {
    throw new DOMException("Upload aborted", "AbortError");
  }

  // Lazy-load ffmpeg.wasm only when needed
  const [{ FFmpeg }, { toBlobURL }] = await Promise.all([
    import("@ffmpeg/ffmpeg"),
    import("@ffmpeg/util"),
  ]);

  if (signal?.aborted) {
    throw new DOMException("Upload aborted", "AbortError");
  }

  const ffmpeg = new FFmpeg();
  let aborted = false;

  const onAbort = () => {
    aborted = true;
    try {
      ffmpeg.terminate();
    } catch {
      // ignore termination errors
    }
  };

  if (signal) {
    signal.addEventListener("abort", onAbort, { once: true });
  }

  ffmpeg.on("progress", ({ progress }) => {
    if (aborted || !onProgress) return;
    const pct = Math.min(99, Math.max(0, Math.round((progress || 0) * 100)));
    onProgress(pct);
  });

  const mountDir = "/input";
  const outputPath = "/speech.mp3";

  try {
    const [coreURL, wasmURL] = await Promise.all([
      toBlobURL(`${FFMPEG_CORE_BASE_URL}/ffmpeg-core.js`, "text/javascript"),
      toBlobURL(`${FFMPEG_CORE_BASE_URL}/ffmpeg-core.wasm`, "application/wasm"),
    ]);

    if (aborted || signal?.aborted) {
      throw new DOMException("Upload aborted", "AbortError");
    }

    await ffmpeg.load({ coreURL, wasmURL });

    if (aborted || signal?.aborted) {
      throw new DOMException("Upload aborted", "AbortError");
    }

    await ffmpeg.createDir(mountDir);
    // WORKERFS streams directly from the File handle without copying the whole video into WASM RAM
    await ffmpeg.mount(
      "WORKERFS" as Parameters<typeof ffmpeg.mount>[0],
      { files: [file] },
      mountDir
    );

    const inputPath = `${mountDir}/${file.name}`;
    const exitCode = await ffmpeg.exec(
      [
        "-i",
        inputPath,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "32k",
        outputPath,
      ],
      undefined,
      { signal }
    );

    if (aborted || signal?.aborted) {
      throw new DOMException("Upload aborted", "AbortError");
    }

    if (exitCode !== 0) {
      throw new Error(`ffmpeg.wasm exited with code ${exitCode}`);
    }

    const rawOutput = await ffmpeg.readFile(outputPath);
    const bytes =
      rawOutput instanceof Uint8Array
        ? new Uint8Array(rawOutput)
        : new TextEncoder().encode(String(rawOutput));

    if (bytes.byteLength === 0) {
      throw new Error("ffmpeg.wasm produced an empty MP3 file");
    }

    onProgress?.(100);
    return new File([bytes], replaceExtensionWithMp3(file.name), {
      type: "audio/mpeg",
      lastModified: file.lastModified,
    });
  } finally {
    if (signal) {
      signal.removeEventListener("abort", onAbort);
    }
    try {
      await ffmpeg.deleteFile(outputPath);
    } catch {
      // ignore
    }
    try {
      await ffmpeg.unmount(mountDir);
    } catch {
      // ignore
    }
    try {
      ffmpeg.terminate();
    } catch {
      // ignore
    }
  }
}

export async function prepareUploadFile(
  file: File,
  options?: PrepareUploadOptions
): Promise<PrepareUploadResult> {
  const { keepOriginalVideo = false, onStageChange, onPrepProgress, signal } =
    options ?? {};

  if (keepOriginalVideo || !isVideoFile(file)) {
    return { file, extracted: false, prepSeconds: 0 };
  }

  const startMs = performance.now();
  onStageChange?.("preparing");
  onPrepProgress?.(0);

  try {
    const mp3File = await extractSpeechMp3FromVideo(file, {
      onProgress: onPrepProgress,
      signal,
    });
    const prepSeconds = Number(((performance.now() - startMs) / 1000).toFixed(2));
    console.info(
      `[AudioExtractor] Extracted ${file.name} (${(file.size / (1024 * 1024)).toFixed(2)} MB) -> ${mp3File.name} (${(mp3File.size / (1024 * 1024)).toFixed(2)} MB) in ${prepSeconds}s`
    );
    return { file: mp3File, extracted: true, prepSeconds };
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) {
      throw err;
    }
    const prepSeconds = Number(((performance.now() - startMs) / 1000).toFixed(2));
    console.warn(
      `[AudioExtractor] Browser audio extraction failed after ${prepSeconds}s, falling back to original file:`,
      err
    );
    return { file, extracted: false, prepSeconds };
  }
}
