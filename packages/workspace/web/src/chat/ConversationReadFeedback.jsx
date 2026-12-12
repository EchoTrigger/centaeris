import { useCallback, useSyncExternalStore } from 'react';
import { useTranslation } from '../i18n';

export function ConversationReadFeedback({ store, placement, error, loading, checking, onCheck }) {
  const { t } = useTranslation();
  const list = useSyncExternalStore(store.subscribeList, store.getListSnapshot, store.getListSnapshot);
  const live = useSyncExternalStore(store.subscribeLive, store.getLiveSnapshot, store.getLiveSnapshot);
  const readContent = useCallback(() => store.getListSnapshot().blockIds.some(id => {
    const body = store.getBlockSnapshot(id)?.body;
    if (!body) return false;
    const content = body.content;
    return Boolean(content?.inlineContent || body.summary || body.message
      || content?.sourceRef && store.getPresentationContentSnapshot(content.sourceRef)?.content
      || body.summaryRef && store.getPresentationContentSnapshot(body.summaryRef)?.content);
  }), [store]);
  const pushedContent = useSyncExternalStore(store.subscribePresentationContent, readContent, readContent);
  const hasContent = pushedContent || readContent() || Boolean(live?.text || live?.reasoning?.text);
  const hasBlocks = list.blockIds.length > 0 || live !== null;
  if ((placement === 'content') !== hasBlocks) return null;
  if (!error || loading && !hasContent) return null;
  return <div className="workspaceConversationFeedback workspaceToolOutputStatus isError" role="alert">
    <span>{t(error)}</span>
    {error === 'operations.acceptedReadFailed' ? <button type="button" disabled={checking} onClick={onCheck}>{t('agentChat.retry')}</button> : null}
  </div>;
}
