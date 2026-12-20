import { ApiError, apiJson } from "./api.ts";
import { MAX_UPLOAD_BATCH_FILES } from "./upload.ts";

export const MAX_UPLOAD_SELECTION_FILES = 1000;

type UploadLimits = { fileMaxBytes: number; bodyMaxBytes: number };
type UploadEntry = File | { file: File };
function fileOf(entry: UploadEntry): File {
  return "file" in entry ? entry.file : entry;
}

type UploadOptions<T> = {
  entries: T[];
  formData: (batch: T[]) => FormData;
  send: (body: FormData, batch: T[]) => Promise<void>;
  signal: AbortSignal;
  onProgress: (completed: number) => void;
};

const encoder = new TextEncoder();
const encodedBytes = (text: string) => encoder.encode(text).length;

// Budget headers and boundaries without reading the files into memory. A singleton
// close to the limit still gets a chance with the browser's actual framing.
function multipartBudget(body: FormData) {
  let bytes = 0;
  for (const [name, part] of body) {
    bytes += 80 + encodedBytes(name);
    if (typeof part === "string") {
      bytes += 64 + encodedBytes(part.replace(/\r\n?|\n/g, "\r\n"));
    } else {
      bytes += 128 + encodedBytes(part.name.replace(/["\r\n]/g, "%XX")) + encodedBytes(part.type) + part.size;
    }
  }
  return bytes;
}

// Only split a rejected write when we know the entire request was refused.
// A timeout or an invalid receipt may follow a successful commit.
function canSplit(error: unknown) {
  if (!(error instanceof Error) || !("status" in error)) return false;
  if (error.status === 413) return true;
  if (error.status === 409) return error.message === "source_import_path_conflict";
  return error.status === 400 && [
    "upload_file_too_large", "upload_body_too_large", "upload_filename_invalid",
    "source_import_filename_invalid", "source_import_path_invalid", "source_import_file_empty",
  ].includes(error.message);
}

export async function uploadInBatches<T extends UploadEntry>({
  entries, formData, send, signal, onProgress,
}: UploadOptions<T>) {
  let completed = 0;
  let error: unknown = null;
  const remaining: T[] = [];
  // next counts settled files, including individual rejections.
  let next = 0;

  async function submit(batch: T[]): Promise<void> {
    signal.throwIfAborted();
    try {
      await send(formData(batch), batch);
    } catch (reason) {
      signal.throwIfAborted();
      if (!canSplit(reason)) throw reason;
      if (batch.length === 1) {
        remaining.push(batch[0]);
        next++;
        error ??= reason;
      } else {
        const middle = Math.ceil(batch.length / 2);
        await submit(batch.slice(0, middle));
        await submit(batch.slice(middle));
      }
      return;
    }
    signal.throwIfAborted();
    next += batch.length;
    completed += batch.length;
    onProgress(completed);
  }

  try {
    signal.throwIfAborted();
    if (entries.length > MAX_UPLOAD_SELECTION_FILES) throw new RangeError("upload_selection_too_large");
    const limits = await apiJson<UploadLimits>("/api/upload-limits", { signal, cache: "no-store" });
    if (Object.keys(limits).length !== 2 || ![limits.bodyMaxBytes, limits.fileMaxBytes].every(
      n => Number.isSafeInteger(n) && n > 0,
    )) throw new Error("upload_limits_invalid");
    while (next < entries.length) {
      signal.throwIfAborted();
      const batch: T[] = [];
      let budget = 80;
      for (const entry of entries.slice(next, next + MAX_UPLOAD_BATCH_FILES)) {
        const file = fileOf(entry);
        if (file.size > limits.fileMaxBytes || file.size >= limits.bodyMaxBytes) {
          if (batch.length) break;
          remaining.push(entry);
          next++;
          error ??= new ApiError("upload_file_too_large", 413);
          continue;
        }
        budget += multipartBudget(formData([entry]));
        if (batch.length && budget > limits.bodyMaxBytes) break;
        batch.push(entry);
      }
      if (batch.length) await submit(batch);
    }
  } catch (reason) {
    signal.throwIfAborted();
    remaining.push(...entries.slice(next));
    error = reason;
  }
  return { completed, remaining, error };
}
