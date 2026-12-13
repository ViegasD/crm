"use client";

import { useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { Bell, Check, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import api from "@/lib/api";
import { subscribeWorkspaceEvents } from "@/lib/websocket";
import { useAuthStore } from "@/stores/auth-store";

interface Notification {
  id: string;
  eventType: "operational.assignment" | "operational.transfer";
  conversationId: string;
  createdAt: string;
  readAt: string | null;
}

interface NotificationPage {
  items: Notification[];
  unreadCount: number;
  hasMore: boolean;
}

const dateFormat = new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "short" });
const pollInterval = 30_000;
const requestTimeout = 10_000;

export function OperationalNotifications({ workspaceId }: { workspaceId: string }) {
  return <NotificationInbox key={workspaceId} workspaceId={workspaceId} />;
}

function NotificationInbox({ workspaceId }: { workspaceId: string }) {
  const accessToken = useAuthStore((state) => state.accessToken);
  const [listing, setListing] = useState<NotificationPage | null>(null);
  const [page, setPage] = useState(1);
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [open, setOpen] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [actionMessage, setActionMessage] = useState("");
  const [marking, setMarking] = useState<string | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const filterRef = useRef<HTMLButtonElement>(null);
  const writeRef = useRef<AbortController | null>(null);
  const dialogId = useId();
  const basePath = `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/operational-notifications`;

  useEffect(() => {
    if (!accessToken) return;
    return subscribeWorkspaceEvents(workspaceId, accessToken, (event) => {
      if (event.type === "operational.updated" || event.type === "workspace.resync") {
        setRefresh((value) => value + 1);
      }
    });
  }, [workspaceId, accessToken]);

  useEffect(() => {
    let request: AbortController | null = null;
    const load = async () => {
      if (document.visibilityState !== "visible") return;
      request?.abort();
      const controller = new AbortController();
      request = controller;
      try {
        const { data } = await api.get<NotificationPage>(basePath, {
          params: { unread_only: unreadOnly, page, page_size: 12 },
          signal: controller.signal,
          timeout: requestTimeout,
        });
        if (!Array.isArray(data?.items) || !Number.isSafeInteger(data.unreadCount) || typeof data.hasMore !== "boolean") {
          throw new Error("A resposta de notificações está indisponível.");
        }
        if (!controller.signal.aborted) {
          setListing(data);
          setLoadError(false);
        }
      } catch {
        if (!controller.signal.aborted) {
          setListing(null);
          setLoadError(true);
        }
      }
    };
    void load();
    const timer = window.setInterval(load, pollInterval);
    document.addEventListener("visibilitychange", load);
    return () => {
      request?.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", load);
    };
  }, [basePath, page, unreadOnly, refresh]);

  useEffect(() => () => writeRef.current?.abort(), []);

  function resetList() {
    setListing(null);
    setLoadError(false);
    setActionMessage("");
  }

  function showNotifications() {
    dialogRef.current?.showModal();
    setOpen(true);
    setActionMessage("");
    setRefresh((value) => value + 1);
  }

  async function markRead(item: Notification, button: HTMLButtonElement) {
    if (writeRef.current) return;
    const controller = new AbortController();
    writeRef.current = controller;
    setMarking(item.id);
    setActionMessage("");
    try {
      await api.put(`${basePath}/${item.id}/read`, undefined, {
        signal: controller.signal,
        timeout: requestTimeout,
      });
      if (controller.signal.aborted) return;
      if (document.activeElement === button) filterRef.current?.focus();
      setActionMessage("Notificação marcada como lida.");
    } catch {
      if (controller.signal.aborted) return;
      setActionMessage("Não foi possível marcar a notificação como lida.");
    } finally {
      if (!controller.signal.aborted) {
        writeRef.current = null;
        setMarking(null);
        setRefresh((value) => value + 1);
      }
    }
  }

  const unread = listing?.unreadCount ?? 0;
  const bellLabel = unread === 0 ? "Notificações" : `Notificações, ${unread} ${unread === 1 ? "não lida" : "não lidas"}`;

  return (
    <>
      <Button
        type="button" variant="ghost" size="icon" className="relative size-11 shrink-0"
        aria-label={bellLabel} aria-haspopup="dialog" aria-expanded={open} aria-controls={dialogId}
        onClick={showNotifications}
      >
        <Bell aria-hidden="true" className="size-5" />
        {unread > 0 && (
          <span aria-hidden="true" className="absolute right-0 top-0 min-w-4 rounded-full bg-primary px-1 text-[10px] font-semibold leading-4 text-white">
            {unread > 99 ? "99+" : unread}
          </span>
        )}
      </Button>

      <dialog
        ref={dialogRef} id={dialogId} aria-labelledby={`${dialogId}-title`}
        onClose={() => setOpen(false)}
        className="fixed inset-x-0 bottom-0 top-auto m-0 max-h-[calc(100dvh-0.5rem)] w-full max-w-none flex-col overflow-hidden rounded-t-xl bg-surface p-0 text-slate-900 shadow-xl backdrop:bg-slate-900/45 open:flex sm:inset-0 sm:m-auto sm:max-h-[calc(100dvh-3rem)] sm:w-[28rem] sm:rounded-xl"
      >
        <header className="flex shrink-0 items-center justify-between gap-2 border-b px-4 py-2">
          <h2 id={`${dialogId}-title`} className="text-base font-semibold">Notificações</h2>
          <Button
            type="button" variant="ghost" size="icon" className="size-11"
            aria-label="Fechar notificações" onClick={() => dialogRef.current?.close()}
          >
            <X aria-hidden="true" className="size-5" />
          </Button>
        </header>
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 border-b px-4 py-1">
          <p className="text-sm tabular-nums text-slate-600" aria-live="polite">
            {listing ? `${unread} ${unread === 1 ? "não lida" : "não lidas"}` : "Transferências e atribuições"}
          </p>
          <Button
            ref={filterRef} type="button" variant={unreadOnly ? "secondary" : "ghost"}
            className="h-11 whitespace-normal text-left" aria-pressed={unreadOnly}
            onClick={() => { resetList(); setPage(1); setUnreadOnly(!unreadOnly); }}
          >
            Somente não lidas
          </Button>
        </div>
        <div className="min-h-0 overflow-y-auto overscroll-contain">
          {actionMessage && <p role="status" className="border-b px-4 py-3 text-sm text-slate-700">{actionMessage}</p>}
          {loadError ? (
            <div className="px-4 py-4">
              <p role="alert" className="mb-2 text-sm text-slate-700">Não foi possível carregar as notificações.</p>
              <Button type="button" variant="outline" className="h-11" onClick={() => {
                resetList();
                setRefresh((value) => value + 1);
              }}>
                Tentar novamente
              </Button>
            </div>
          ) : !listing ? (
            <p role="status" className="px-4 py-5 text-sm text-slate-600">Carregando notificações…</p>
          ) : listing.items.length === 0 ? (
            <p className="px-4 py-5 text-sm text-slate-600">
              {page > 1 ? "Nenhuma notificação nesta página."
                : unreadOnly ? "Nenhuma notificação não lida." : "Atribuições e transferências para você aparecem aqui."}
            </p>
          ) : (
            <ul className="divide-y">
              {listing.items.map((item) => (
                <li key={item.id} className="px-4 py-3">
                  <div className="flex flex-wrap items-baseline justify-between gap-x-2">
                    <p id={`${dialogId}-item-${item.id}`} className="text-sm font-semibold">
                      {item.eventType === "operational.transfer" ? "Conversa transferida para você" : "Conversa atribuída a você"}
                    </p>
                    {!item.readAt && <span className="text-xs font-medium text-primary">Não lida</span>}
                  </div>
                  <time dateTime={item.createdAt} className="text-xs tabular-nums text-slate-600">
                    {dateFormat.format(new Date(item.createdAt))}
                  </time>
                  <div className="mt-1 flex flex-wrap gap-x-2">
                    <Link
                      href={`/inbox?conv=${item.conversationId}`} prefetch={false}
                      aria-describedby={`${dialogId}-item-${item.id}`}
                      onClick={() => dialogRef.current?.close()}
                      className="inline-flex min-h-11 items-center rounded-md px-2 text-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                    >
                      Abrir conversa
                    </Link>
                    {!item.readAt && (
                      <Button
                        type="button" variant="ghost" className="h-11 px-2 text-slate-700"
                        aria-describedby={`${dialogId}-item-${item.id}`} aria-disabled={marking !== null}
                        onClick={(event) => void markRead(item, event.currentTarget)}
                      >
                        <Check aria-hidden="true" className="size-4" />
                        {marking === item.id ? "Marcando…" : "Marcar como lida"}
                      </Button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>
        {listing && (page > 1 || listing.hasMore) && (
          <nav aria-label="Páginas de notificações" className="flex shrink-0 items-center justify-between gap-2 border-t px-4 py-1">
            <Button type="button" variant="ghost" className="h-11" disabled={page === 1}
              onClick={() => { resetList(); setPage((value) => value - 1); }}>Anterior</Button>
            <span className="text-sm tabular-nums text-slate-600">Página {page}</span>
            <Button type="button" variant="ghost" className="h-11" disabled={!listing.hasMore}
              onClick={() => { resetList(); setPage((value) => value + 1); }}>Próxima</Button>
          </nav>
        )}
      </dialog>
    </>
  );
}
