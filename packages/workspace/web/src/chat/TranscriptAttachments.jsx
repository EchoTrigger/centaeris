import { AttachmentCard, LocalAttachmentCard, localAttachmentKey } from "./AttachmentCard";
import { attachmentIsImage } from "./attachments.mjs";

export function TranscriptAttachments({ attachments, files = [], onPreview }) {
  if (!attachments.length && !files.length) return null;
  const card = (item) => <AttachmentCard key={item.id} attachment={item} className="workspaceSentAttachment"
    onPreview={onPreview ? () => onPreview(item) : undefined} />;
  const localCard = (file) => <LocalAttachmentCard key={localAttachmentKey(file)} file={file} className="workspaceSentAttachment" />;
  const images = [...attachments.filter(attachmentIsImage).map(card), ...files.filter(file => file.type.startsWith("image/")).map(localCard)];
  const documents = [...attachments.filter(item => !attachmentIsImage(item)).map(card), ...files.filter(file => !file.type.startsWith("image/")).map(localCard)];
  return <div className="workspaceSentAttachments">
    {images.length ? <div className="workspaceSentImages">{images}</div> : null}
    {documents.length ? <div className="workspaceSentFiles">{documents}</div> : null}
  </div>;
}
