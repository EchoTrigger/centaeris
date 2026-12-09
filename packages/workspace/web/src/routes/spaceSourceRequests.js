import { useEffect, useRef, useState } from "react";
import { apiJson } from "../api";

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

export function sourceUnavailable(error) {
  return [401, 403, 404, 410].includes(error?.status);
}

export async function readWordIndex(endpoint, signal) {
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

export function isWordObject(object) {
  return object.objectType === "file" && /\.docx?$/i.test(object.displayPath);
}

export function canIndexWordObject(object) {
  const docx = /\.docx$/i.test(object.displayPath);
  const sameExtension = docx ? /\.docx$/i.test(object.displayName) : /\.doc$/i.test(object.displayName);
  const wordType = docx ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document" : "application/msword";
  return Boolean(object.sha256 && sameExtension && object.contentType === wordType);
}
