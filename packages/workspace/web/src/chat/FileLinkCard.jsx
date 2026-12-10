import { ChevronRight } from "lucide-react";
import { filePresentation } from "./filePresentation.mjs";

/** @param {{ filename: string, contentType?: string, description?: import("react").ReactNode, descriptionId?: string }} props */
function FileCardContent({ filename, contentType = "", description, descriptionId }) {
  const { Icon, label } = filePresentation(filename, contentType);
  return <>
    <Icon className="fileLinkCardIcon" aria-hidden="true" />
    <span className="fileLinkCardCopy">
      <span className="fileLinkCardName">{filename}</span>
      <small id={descriptionId}>{description ?? label}</small>
    </span>
    <ChevronRight className="fileLinkCardChevron" aria-hidden="true" />
  </>;
}

/** @param {{ filename: string, href: string, contentType?: string, id?: string, onClick?: import("react").MouseEventHandler<HTMLAnchorElement>, download?: boolean }} props */
export function FileLinkCard({ filename, href, contentType, id, onClick, download }) {
  return <a className="fileLinkCard" id={id} href={href} onClick={onClick} download={download} aria-label={filename}>
    <FileCardContent filename={filename} contentType={contentType} />
  </a>;
}

/** @param {{ filename: string, description: import("react").ReactNode, id: string, onClick?: () => void }} props */
export function FilePreviewCard({ filename, description, id, onClick }) {
  const descriptionId = `${id}-description`;
  return <button className="fileLinkCard" type="button" id={id} aria-label={filename} aria-describedby={descriptionId}
    onClick={onClick} disabled={!onClick}>
    <FileCardContent filename={filename} description={description} descriptionId={descriptionId} />
  </button>;
}
