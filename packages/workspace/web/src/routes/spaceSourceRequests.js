import { useEffect, useRef, useState } from "react";
import { apiJson } from "../api";
import { MAX_UPLOAD_SELECTION_FILES, uploadInBatches } from "../uploadBatches";

export function useSourceMutation() {
  const active = useRef(null);
  const [state, setState] = useState({ status: "idle" });
  useEffect(() => () => active.current?.abort(), []);

  async function mutate(send) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setState({ status: "pending" });
    try {
      const result = await send(controller.signal);
      if (!controller.signal.aborted) {
        setState({ status: "idle" });
        return result;
      }
    } catch (error) {
      if (!controller.signal.aborted) setState({ status: "error", error });
    } finally {
      active.current = null;
    }
  }

  return { pending: state.status === "pending", error: state.error, mutate, clearError: () => setState({ status: "idle" }) };
}

const documentTypes = new Map([
  [".doc", "application/msword"],
  [".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
  [".pdf", "application/pdf"],
  [".txt", "text/plain"],
  [".md", "text/markdown"],
]);
const documentExtension = (path) => /(?:^|\/)[^/]+(\.[^./]+)$/.exec(path?.toLowerCase() ?? "")?.[1];
export const sourceDocumentAccept = [...documentTypes.keys()].join(",");

export function documentBatchError(entries) {
  if (entries.length > MAX_UPLOAD_SELECTION_FILES) return "space.importLimit";
  if (entries.some(({ path }) => !documentTypes.has(documentExtension(path)))) return "space.importWrongType";
  if (new Set(entries.map(({ path }) => path)).size !== entries.length) return "space.importDuplicate";
  return null;
}

function documentFormData(entries) {
  const body = new FormData();
  for (const { file, path } of entries) {
    body.append("files", file);
    body.append("displayPaths", path);
  }
  return body;
}

export async function importDocuments(endpoint, entries, signal, onProgress, accepted = 0) {
  const { remaining, completed, error } = await uploadInBatches({
    entries, signal, formData: documentFormData,
    onProgress: count => onProgress(accepted + count),
    async send(body, batch) {
      const { objects } = await apiJson(`${endpoint}/objects/import`, { method: "POST", signal, body });
      if (!Array.isArray(objects) || objects.length !== batch.length
        || objects.some((item, index) => !item?.objectId || item.displayPath !== batch[index].path)
        || new Set(objects.map(item => item.objectId)).size !== batch.length) {
        throw new Error("source_import_response_invalid");
      }
    },
  });
  const count = accepted + completed;
  return remaining.length ? { status: "failed", entries: remaining, error, count } : { status: "accepted", count };
}

export function sourceUnavailable(error) {
  return [401, 403, 404, 410].includes(error?.status);
}

export async function readDocumentIndex(endpoint, signal) {
  const objects = [];
  let cursor = null;
  let processingSpecDigest;
  do {
    const page = await apiJson(`${endpoint}/objects/index${cursor ? `?${new URLSearchParams({ cursor })}` : ""}`, { signal });
    if (cursor !== null && processingSpecDigest !== page.processingSpecDigest) throw new Error("source_index_changed");
    processingSpecDigest = page.processingSpecDigest;
    objects.push(...page.objects);
    cursor = page.nextCursor;
  } while (cursor);
  return { objects, processingSpecDigest };
}

export function isSourceDocument(object) {
  return object.objectType === "file" && documentTypes.has(documentExtension(object.displayPath));
}

export function canIndexSourceDocument(object) {
  const extension = documentExtension(object.displayPath);
  return Boolean(object.sha256 && extension === documentExtension(object.displayName) && documentTypes.get(extension) === object.contentType);
}
