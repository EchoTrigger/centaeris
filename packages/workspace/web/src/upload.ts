export const MAX_UPLOAD_BATCH_FILES = 50;

export async function sha256Hex(bytes: ArrayBuffer): Promise<string> {
  return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

type LibraryUpload = { id: string; displayName: string; sha256: string; sizeBytes: number };
type UploadResponse = {
  libraryObjects: LibraryUpload[];
  assets: { id: string; assetKind: string; displayName: string; asset: LibraryUpload }[];
};

export async function sessionUploadMatches(files: File[], { libraryObjects, assets }: UploadResponse) {
  if (!Array.isArray(libraryObjects) || !Array.isArray(assets)
    || !assets.length || assets.length > files.length || assets.length !== libraryObjects.length
    || assets.some((link, index) => {
      const item = libraryObjects[index];
      return !link?.id || !item?.id || link.assetKind !== "userLibraryObject"
        || link.asset?.id !== item.id || link.asset.sha256 !== item.sha256 || link.asset.sizeBytes !== item.sizeBytes;
    })
    || new Set(assets.map(link => link.id)).size !== assets.length) return false;
  return libraryUploadMatches(files, libraryObjects, assets);
}

export async function libraryUploadMatches(files: readonly File[], libraryObjects: LibraryUpload[], assets?: UploadResponse["assets"]) {
  if (!Array.isArray(libraryObjects) || !libraryObjects.length || libraryObjects.length > files.length
    || libraryObjects.some(item => !item?.id || !item.displayName)
    || new Set(libraryObjects.map(item => item.id)).size !== libraryObjects.length) return false;

  if (files.length === libraryObjects.length && files.every((file, index) =>
    (!assets || file.name === assets[index].displayName) && file.name === libraryObjects[index].displayName
    && file.size === libraryObjects[index].sizeBytes)) return true;

  // The library numbers name collisions and keeps only the first occurrence of each digest.
  const seen = new Set<string>();
  for (const file of files) {
    const hash = "sha256:" + await sha256Hex(await file.arrayBuffer());
    if (seen.has(hash)) continue;
    const item = libraryObjects[seen.size];
    if (item?.sha256 !== hash || item.sizeBytes !== file.size) return false;
    seen.add(hash);
  }
  return seen.size === libraryObjects.length;
}
