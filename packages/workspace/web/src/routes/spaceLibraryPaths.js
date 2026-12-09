import { apiJson } from "../api";

export function libraryFolderUrl(materialsUrl, folderId) {
  return folderId ? `${materialsUrl}?folder=${encodeURIComponent(folderId)}` : materialsUrl;
}

export async function loadLibraryFolderPath(folderId, signal) {
  const path = [];
  for (let parentId = folderId; parentId;) {
    const { object } = await apiJson(`/api/library/${encodeURIComponent(parentId)}`, { signal });
    path.unshift(object);
    parentId = object.parentFolderId;
  }
  return path;
}
