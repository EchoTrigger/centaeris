import { apiUrl } from "../api";
import { i18n } from "../i18n";
import { codePreviewCanRender } from "./codePreviewFormats.mjs";
import { officeFileType } from "./officeFormats.mjs";

export function officePreviewUrl(kind, id, attachmentId) {
  const previewUrl = apiUrl(`/api/office-preview/${encodeURIComponent(kind)}/${encodeURIComponent(id)}?lang=${i18n.language === "en" ? "en" : "zh-CN"}`);
  return attachmentId ? `${previewUrl}&attachmentId=${encodeURIComponent(attachmentId)}` : previewUrl;
}

function libraryAttachmentUrl(link, action) {
  return apiUrl(`/api/library/${encodeURIComponent(link.asset.id)}/${action}?attachmentId=${encodeURIComponent(link.id)}`);
}

export function attachmentDownloadUrl(link) {
  if (link.assetKind === "userLibraryObject") return libraryAttachmentUrl(link, "download");
  if (link.assetKind === "sourceObject") return apiUrl(`/api/source-objects/${encodeURIComponent(link.asset.id)}/download?attachmentId=${encodeURIComponent(link.id)}`);
  if (link.assetKind === "artifact") return apiUrl(`/api/artifacts/${link.asset.id}/download`);
  throw new Error(`unsupported attachment assetKind: ${link.assetKind}`);
}

export function attachmentPreviewUrl(link) {
  if (officeFileType(link.displayName || link.asset?.displayName || "")) return officePreviewUrl(link.assetKind, link.asset.id, link.assetKind === "artifact" ? undefined : link.id);
  return link.assetKind === "userLibraryObject"
    ? libraryAttachmentUrl(link, "preview")
    : attachmentDownloadUrl(link);
}

export function attachmentIsImage(link) {
  return (link.contentType || link.asset?.contentType || "").startsWith("image/");
}

export function attachmentCanPreview(link) {
  const contentType = link.contentType || link.asset?.contentType || "";
  return attachmentIsImage(link)
    || Boolean(officeFileType(link.displayName || link.asset?.displayName || ""))
    || (link.assetKind === "userLibraryObject" && (contentType === "application/pdf" || contentType.startsWith("text/")
      || codePreviewCanRender(link.displayName || link.asset?.displayName, contentType)));
}
