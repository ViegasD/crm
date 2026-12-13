"use client";
import { Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { ArrowLeft, PanelRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useAuthStore } from "@/stores/auth-store";
import { useConversationStore } from "@/stores/conversation-store";
import { ConversationList, MessageThread, ReplyBox, ConversationHeader, ConversationSidePanel } from "@/components/inbox";
import { PublicReplyComposer } from "@/components/inbox/public-reply-composer";
import { subscribeWorkspaceEvents } from "@/lib/websocket";
import { conversationsApi, messagesApi } from "@/lib/api";
import type { Conversation, Message } from "@/types/conversation";

function hasPendingAttachments(message: Message): boolean {
  return (message.attachments ?? []).some((attachment) =>
    !attachment.downloadStatus && (attachment.ready === false || !attachment.url));
}

export default function InboxPage() {
  return <Suspense fallback={<p role="status" className="p-4 text-sm text-slate-600">Carregando conversas…</p>}><InboxContent /></Suspense>;
}

function InboxContent() {
  const router = useRouter();
  const linkId = useSearchParams().get("conv");
  const { currentWorkspace, accessToken } = useAuthStore();
  const { activeId, setActiveId, upsertConversation, appendMessage, updateMessage, conversations } = useConversationStore();
  const [linked, setLinked] = useState<Conversation | null>(null);
  const [linkError, setLinkError] = useState("");
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const pendingRefreshesRef = useRef<Map<string, number>>(new Map());
  const workspaceId = currentWorkspace?.id;

  useEffect(() => {
    if (!workspaceId || !linkId) return;
    let current = true;
    setLinkError("");
    setLinked(null);
    setDetailsOpen(false);
    conversationsApi.get(workspaceId, linkId).then(({ data }) => {
      if (!current) return;
      setLinked(data);
      upsertConversation(data);
      setActiveId(data.id);
    }).catch(() => {
      if (current) {
        setActiveId(null);
        setLinkError("Esta conversa não está disponível nesta empresa.");
      }
    });
    return () => { current = false; };
  }, [workspaceId, linkId, setActiveId, upsertConversation]);

  // WebSocket — connect once per workspace
  useEffect(() => {
    if (!currentWorkspace || !accessToken) return;
    const pendingRefreshes = pendingRefreshesRef.current;
    let active = true;

    const fetchConversationMessage = async (conversationId: string, messageId: string): Promise<Message | null> => {
      if (!messageId || !active) return null;
      const r = await messagesApi.get(currentWorkspace.id, conversationId, messageId);
      return active ? r.data as Message : null;
    };

    const schedulePendingRefresh = (conversationId: string, messageId: string, attempt = 1): void => {
      if (attempt > 5 || pendingRefreshes.has(messageId)) {
        return;
      }

      const timeoutId = window.setTimeout(async () => {
        pendingRefreshes.delete(messageId);
        try {
          const refreshed = await fetchConversationMessage(conversationId, messageId);
          if (!refreshed) {
            return;
          }
          updateMessage(refreshed);
          if (hasPendingAttachments(refreshed)) {
            schedulePendingRefresh(conversationId, messageId, attempt + 1);
          }
        } catch {
          schedulePendingRefresh(conversationId, messageId, attempt + 1);
        }
      }, attempt * 1500);

      pendingRefreshes.set(messageId, timeoutId);
    };

    const unsub = subscribeWorkspaceEvents(currentWorkspace.id, accessToken, async (event) => {
      if (event.type === "workspace.resync") {
        setRefreshVersion((version) => version + 1);
      }
      if ((event.type === "message.new" || event.type === "message.updated")
          && typeof event.conversation_id === "string" && typeof event.message_id === "string") {
        try {
          const freshMessage = await fetchConversationMessage(event.conversation_id, event.message_id);
          if (freshMessage) {
            if (event.type === "message.new") appendMessage(freshMessage);
            else updateMessage(freshMessage);
            if (hasPendingAttachments(freshMessage)) {
              schedulePendingRefresh(event.conversation_id, freshMessage.id);
            }
          }
        } catch { /* ignore */ }
      }
      if (event.type === "conversation.updated" && typeof event.conversation_id === "string") {
        try {
          const r = await conversationsApi.get(currentWorkspace.id, event.conversation_id);
          if (active) upsertConversation(r.data as Conversation);
        } catch { /* ignore */ }
      }
    });

    return () => {
      active = false;
      for (const timeoutId of pendingRefreshes.values()) {
        window.clearTimeout(timeoutId);
      }
      pendingRefreshes.clear();
      unsub();
    };
  }, [currentWorkspace?.id, accessToken]); // eslint-disable-line react-hooks/exhaustive-deps

  const activeConversation = conversations.find((conversation) => conversation.id === activeId && conversation.workspaceId === workspaceId)
    ?? (linked?.id === activeId && linked?.workspaceId === workspaceId ? linked : null);

  if (!currentWorkspace) {
    return (
      <div className="flex h-full items-center justify-center text-muted text-sm">
        No workspace selected
      </div>
    );
  }

  return (
    <div className="flex h-full min-w-0 flex-col md:flex-row">
      <div className={`${activeConversation ? "hidden md:flex" : "flex"} h-full min-h-0 w-full flex-col md:w-72 md:shrink-0`}>
        {linkError && <p role="alert" className="border-b border-border bg-white p-3 text-sm text-danger">{linkError}</p>}
        <ConversationList workspaceId={currentWorkspace.id} refreshVersion={refreshVersion} />
      </div>

      {activeConversation && <div className="flex shrink-0 justify-between gap-2 border-b border-border bg-white p-2 md:hidden">
        <Button variant="ghost" size="sm" onClick={() => {
          setActiveId(null); setDetailsOpen(false);
          if (linkId) router.replace("/inbox", { scroll: false });
        }}>
          <ArrowLeft className="size-4" /> Conversas
        </Button>
        <Button variant="outline" size="sm" aria-expanded={detailsOpen} onClick={() => setDetailsOpen((open) => !open)}>
          <PanelRight className="size-4" /> {detailsOpen ? "Fechar detalhes" : "Detalhes"}
        </Button>
      </div>}
      <div className={`${activeConversation ? detailsOpen ? "hidden xl:flex" : "flex" : "hidden md:flex"} min-h-0 min-w-0 flex-1 flex-col`}>
        {activeConversation ? (
          <>
            <ConversationHeader workspaceId={currentWorkspace.id} conversation={activeConversation} />
            <MessageThread workspaceId={currentWorkspace.id} conversationId={activeConversation.id} refreshVersion={refreshVersion} />
            {activeConversation.status !== "resolved" && (activeConversation.metaSocialMode === "public"
              ? <PublicReplyComposer key={`${currentWorkspace.id}:${activeConversation.id}`}
                  workspaceId={currentWorkspace.id} conversationId={activeConversation.id} />
              : <ReplyBox key={`${currentWorkspace.id}:${activeConversation.id}`}
                  workspaceId={currentWorkspace.id} conversationId={activeConversation.id}
                  socialDirect={activeConversation.metaSocialMode === "direct"}
                  channelType={activeConversation.channelType}
                  whatsappShared={activeConversation.whatsappShared} whatsappWindowUntil={activeConversation.whatsappWindowUntil} />)}
          </>
        ) : (
          <div className="flex flex-1 items-center justify-center text-muted text-sm">
            Select a conversation
          </div>
        )}
      </div>
      {activeConversation && (
        <>
          <div className="hidden border-l border-border bg-white p-1 md:flex xl:hidden">
            <Button variant="ghost" size="icon" aria-label={detailsOpen ? "Fechar detalhes" : "Detalhes da conversa"}
              title={detailsOpen ? "Fechar detalhes" : "Detalhes da conversa"} aria-expanded={detailsOpen}
              onClick={() => setDetailsOpen((open) => !open)}><PanelRight className="size-4" /></Button>
          </div>
          <ConversationSidePanel
            workspaceId={currentWorkspace.id}
            conversationId={activeConversation.id}
            contactId={activeConversation.contactId}
            contactName={activeConversation.contactName}
            whatsappShared={activeConversation.whatsappShared}
            linkedWebchat={activeConversation.linkedWebchat}
            identityEligible={!activeConversation.isPrivate && !activeConversation.groupTasksAvailable &&
              (activeConversation.whatsappShared || activeConversation.channelType === "telegram" ||
                activeConversation.metaSocialMode === "direct")}
            webchatCaptureAvailable={activeConversation.webchatCaptureAvailable}
            groupTasksAvailable={activeConversation.groupTasksAvailable}
            resolved={activeConversation.status === "resolved"}
            compactView={detailsOpen}
          />
        </>
      )}
    </div>
  );
}

