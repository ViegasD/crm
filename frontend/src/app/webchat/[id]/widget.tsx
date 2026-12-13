"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { FileText, MessageCircle, Paperclip, Send, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/form";
import { BookingRequests } from "./booking-requests";

type Entry = {
  id: string;
  direction: "visitor" | "agent";
  content: string | null;
  created_at: string;
  attachment_name?: string | null;
  attachment_downloadable?: boolean;
};
type Transcript = { messages: Entry[]; closed: boolean };
type JoinState = "loading" | "ready" | "busy" | "active" | "unavailable" | "ended";
type Site = { id: string; display_name: string; lead_capture_fields?: ("email" | "phone")[] };
type Handoff = { token: string; expires_at: string };
type RequestedDocument = { id: string; title: string; status: "pending" | "received" };

function newOpeningKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

async function checkedRequest(path: string, options?: RequestInit) {
  const response = await fetch(path, { ...options, credentials: "omit", cache: "no-store" });
  if (!response.ok) throw new Error(String(response.status));
  return response;
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  return (await checkedRequest(path, options)).json();
}

export default function WebchatWidget({ join = false }: { join?: boolean }) {
  const { id } = useParams<{ id: string }>();
  return <Widget key={id} id={id} join={join} />;
}

function Widget({ id, join }: { id: string; join: boolean }) {
  const base = `/api/v1/public/webchat/sites/${encodeURIComponent(id)}`;
  const savedSession = join ? `crm-webchat-continuity:${id}` : `crm-webchat-session:${id}`;
  const [joinState, setJoinState] = useState<JoinState>(join ? "loading" : "active");
  const invitation = useRef("");
  const [deviceInvite, setDeviceInvite] = useState(false);
  const initialized = useRef(false);
  const [site, setSite] = useState<Site | null>(null);
  const [token, setToken] = useState("");
  const [entries, setEntries] = useState<Entry[]>([]);
  const [closed, setClosed] = useState(false);
  const [message, setMessage] = useState("");
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const [verified, setVerified] = useState(false);
  const [handoff, setHandoff] = useState<{ url: string; expiresAt: number } | null>(null);
  const [deviceAction, setDeviceAction] = useState<"creating" | "leaving" | null>(null);
  const [copied, setCopied] = useState(false);
  const [shareContact, setShareContact] = useState(false);
  const [downloading, setDownloading] = useState<string | null>(null);
  const pending = useRef<{ text: string; id: string } | null>(null);
  const pendingOpening = useRef<{ body: string; key: string } | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const requestedFile = useRef<RequestedDocument | null>(null);
  const [requests, setRequests] = useState<RequestedDocument[]>([]);
  const [attachment, setAttachment] = useState<{ file: File; id: string; request?: RequestedDocument } | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    request<Site>(base, { signal: controller.signal }).then(setSite)
      .catch(() => { if (!controller.signal.aborted) setError("Atendimento indisponível."); });
    return () => controller.abort();
  }, [base]);

  useEffect(() => {
    if (initialized.current) return;
    initialized.current = true;
    const hash = join ? window.location.hash : "";
    if (hash) {
      window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
    }
    if (join && window.self !== window.top) {
      setJoinState("unavailable");
      return;
    }
    if (hash) {
      try { sessionStorage.removeItem(savedSession); } catch { /* Memory-only session. */ }
      const match = /^#(handoff=)?([A-Za-z0-9_-]{43})$/.exec(hash);
      if (match) {
        setDeviceInvite(Boolean(match[1]));
        invitation.current = match[2];
        setJoinState("ready");
      } else {
        setJoinState("unavailable");
      }
      return;
    }
    let saved = "";
    try { saved = sessionStorage.getItem(savedSession) ?? ""; } catch { /* Memory-only session. */ }
    setToken(saved);
    if (join) setJoinState(saved ? "active" : "unavailable");
  }, [join, savedSession]);

  useEffect(() => {
    if (!token) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const data = await request<Transcript>(base + "/messages", {
          headers: { Authorization: `Bearer ${token}` }, signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setEntries(data.messages);
        setClosed(data.closed);
        if (join) {
          setVerified(true);
          if (!data.closed) {
            void request<{ items: RequestedDocument[] }>(base + "/document-requests", {
              headers: { Authorization: `Bearer ${token}` }, signal: controller.signal,
            }).then((result) => {
              if (!controller.signal.aborted && Array.isArray(result.items)) setRequests(result.items);
            }).catch(() => { /* Keep chat usable if request state is temporarily unavailable. */ });
          }
        }
        if (!data.closed && !controller.signal.aborted) timer = setTimeout(refresh, 5500);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof Error && error.message === "404") {
          try { sessionStorage.removeItem(savedSession); } catch { /* No storage. */ }
          setToken("");
          setAttachment(null);
          setEntries([]);
          setRequests([]);
          setHandoff(null);
          if (join) setJoinState("ended");
          setStatus("A sessão terminou. Você pode iniciar outra conversa.");
        } else {
          timer = setTimeout(refresh, 10000);
        }
      }
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [base, join, savedSession, token]);

  useEffect(() => { bottom.current?.scrollIntoView({ block: "nearest" }); }, [entries.length]);

  useEffect(() => {
    if (!handoff) return;
    const timer = window.setTimeout(() => setHandoff(null), Math.max(0, handoff.expiresAt - Date.now()));
    return () => window.clearTimeout(timer);
  }, [handoff]);

  async function acceptInvitation() {
    if (!invitation.current || joinState !== "ready") return;
    setJoinState("busy");
    setError("");
    try {
      const endpoint = deviceInvite ? "/continuity/handoff/redeem" : "/continuity/redeem";
      const result = await request<Transcript & { resume_token: string }>(base + endpoint, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: invitation.current }),
        signal: AbortSignal.timeout(12000),
      });
      invitation.current = "";
      try { sessionStorage.setItem(savedSession, result.resume_token); } catch { /* Memory-only session. */ }
      setToken(result.resume_token);
      setEntries(result.messages);
      setJoinState("active");
      setStatus(deviceInvite ? "Atendimento transferido para este dispositivo." : "Atendimento conectado.");
    } catch (error) {
      if (error instanceof Error && error.message === "404") {
        invitation.current = "";
        setJoinState("unavailable");
        return;
      }
      setError(error instanceof Error && error.message === "409"
        ? "O WhatsApp ainda está confirmando o envio. Tente novamente em instantes."
        : "Não foi possível abrir o chat. Confira sua conexão e tente novamente.");
      setJoinState("ready");
    }
  }

  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = message.trim();
    if ((!text && !attachment) || sending || deviceAction || !site || (join && !token)) return;
    const form = new FormData(event.currentTarget);
    const captureFields = site.lead_capture_fields ?? [];
    const capture = Object.fromEntries(captureFields.flatMap((field) => {
      const value = String(form.get(field) ?? "").trim();
      return value ? [[field, value]] : [];
    }));
    const optedIn = !token && !join && shareContact && captureFields.length > 0;
    if (optedIn && Object.keys(capture).length === 0) {
      setError("Informe um dado de contato ou desmarque a opção de compartilhamento.");
      return;
    }
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    setSending(true);
    setError("");
    try {
      if (token && attachment) {
        const params = new URLSearchParams({ filename: attachment.file.name });
        if (attachment.request) params.set("document_request_id", attachment.request.id);
        const result = await request<Entry>(`${base}/attachments/${attachment.id}?${params}`, {
          method: "POST", headers: { Authorization: `Bearer ${token}`, "Content-Type": attachment.file.type },
          body: attachment.file, signal: AbortSignal.timeout(30_000),
        });
        setEntries((current) => current.some((entry) => entry.id === result.id) ? current : [...current, result]);
        if (attachment.request) {
          setRequests((current) => current.map((item) => item.id === attachment.request?.id
            ? { ...item, status: "received" } : item));
        }
        setAttachment(null);
      } else if (token) {
        headers.Authorization = `Bearer ${token}`;
        if (pending.current?.text !== text) pending.current = { text, id: crypto.randomUUID() };
        const result = await request<Entry>(base + "/messages", { method: "POST", headers,
          body: JSON.stringify({ content: text, client_message_id: pending.current.id }) });
        setEntries((current) => current.some((entry) => entry.id === result.id) ? current : [...current, result]);
        pending.current = null;
      } else {
        const opening = {
          content: text, name: String(form.get("name") ?? "").trim() || null,
          ...(optedIn ? { lead_capture: { consent: true, ...capture } } : {}),
        };
        const body = JSON.stringify(opening);
        if (pendingOpening.current?.body !== body) pendingOpening.current = { body, key: newOpeningKey() };
        const result = await request<Transcript & { resume_token: string }>(base + "/sessions", { method: "POST", headers,
          body: JSON.stringify(site.lead_capture_fields ? { ...opening, opening_key: pendingOpening.current.key } : opening),
          signal: AbortSignal.timeout(12000) });
        pendingOpening.current = null;
        setShareContact(false);
        try { sessionStorage.setItem(savedSession, result.resume_token); } catch { /* Memory-only session. */ }
        setEntries(result.messages);
        setToken(result.resume_token);
      }
      if (!attachment) setMessage("");
      setStatus(attachment?.request ? "Documento enviado." : "Mensagem enviada.");
    } catch (error) {
      const code = error instanceof Error ? error.message : "";
      if (optedIn && code === "422") {
        const updated = await request<Site>(base).catch(() => null);
        if (updated) setSite(updated);
        if (updated && JSON.stringify(updated.lead_capture_fields ?? []) !== JSON.stringify(captureFields)) {
          setShareContact(false);
          pendingOpening.current = null;
          setError("As opções de contato mudaram. Revise o formulário e envie novamente.");
        } else {
          setError("Confira os dados de contato e tente novamente.");
        }
        return;
      }
      setError(code === "429" ? "Aguarde um momento para enviar outra mensagem."
        : code === "415" ? "O conteúdo do arquivo precisa ser PDF, PNG ou JPEG."
        : "Não foi possível enviar. Confira sua conexão e tente novamente.");
    } finally { setSending(false); }
  }

  const startNewPath = `/webchat/${encodeURIComponent(id)}`;

  async function createHandoff() {
    if (!verified || !token || closed || deviceAction || sending) return;
    setDeviceAction("creating");
    setHandoff(null);
    setCopied(false);
    setError("");
    try {
      const result = await request<Handoff>(base + "/continuity/handoff", {
        method: "POST", headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(12_000),
      });
      const url = new URL(startNewPath + "/join", window.location.origin);
      url.hash = "handoff=" + result.token;
      setHandoff({ url: url.href, expiresAt: Date.parse(result.expires_at) });
    } catch {
      setError("Não foi possível gerar o link de transferência. Tente novamente.");
    } finally {
      setDeviceAction(null);
    }
  }

  async function copyHandoff() {
    if (!handoff) return;
    try {
      await navigator.clipboard.writeText(handoff.url);
      setCopied(true);
    } catch {
      setError("Selecione e copie o endereço no campo Link de uso único.");
    }
  }

  async function logout() {
    if (!verified || !token || deviceAction || sending) return;
    setDeviceAction("leaving");
    setError("");
    try {
      await checkedRequest(base + "/continuity/logout", {
        method: "POST", headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(12_000),
      });
      try { sessionStorage.removeItem(savedSession); } catch { /* Memory-only session. */ }
      setToken("");
      setEntries([]);
      setMessage("");
      setAttachment(null);
      setHandoff(null);
      setJoinState("ended");
      setStatus("Você saiu deste atendimento.");
    } catch {
      setError("Não foi possível sair do atendimento. Tente novamente.");
    } finally {
      setDeviceAction(null);
    }
  }

  async function downloadAttachment(messageId: string, filename: string) {
    if (!token || closed || downloading) return;
    setDownloading(messageId);
    setError("");
    try {
      const response = await fetch(`${base}/messages/${encodeURIComponent(messageId)}/attachment`, {
        headers: { Authorization: `Bearer ${token}` }, credentials: "omit", cache: "no-store",
        redirect: "error", signal: AbortSignal.timeout(15_000),
      });
      if (!response.ok) throw new Error(String(response.status));
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setStatus("Download iniciado.");
    } catch (error) {
      setError(error instanceof Error && error.message === "404"
        ? "Este anexo não está mais disponível nesta sessão."
        : "Não foi possível baixar o anexo. Tente novamente.");
    } finally { setDownloading(null); }
  }

  function chooseAttachment(event: React.ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    const selectedRequest = requestedFile.current;
    requestedFile.current = null;
    event.currentTarget.value = "";
    if (!file) return;
    if (!["application/pdf", "image/png", "image/jpeg"].includes(file.type) || file.size > 5 * 1024 * 1024) {
      setError("Selecione um PDF, PNG ou JPEG de até 5 MB.");
      return;
    }
    setError("");
    setAttachment({ file, id: crypto.randomUUID(), request: selectedRequest ?? undefined });
  }

  return <main className="mx-auto flex min-h-dvh max-w-xl flex-col bg-white">
    <header className="flex items-center gap-2 border-b border-border px-4 py-3">
      <MessageCircle className="size-5 text-primary" aria-hidden="true" />
      <h1 className="text-base font-semibold">{site?.display_name ?? "Atendimento"}</h1>
    </header>
    {joinState !== "active" ? <section className="flex flex-col items-start gap-3 px-4 py-6" aria-labelledby="join-heading">
      <h2 id="join-heading" className="text-lg font-semibold">
        {joinState === "ended" ? "Sessão encerrada neste dispositivo"
          : joinState === "unavailable" ? (deviceInvite ? "Link de transferência indisponível" : "Convite indisponível")
          : deviceInvite ? "Continue neste dispositivo" : "Continue seu atendimento"}
      </h2>
      {joinState === "loading" ? <p className="text-sm text-slate-600" role="status">Carregando convite…</p>
        : joinState === "unavailable" || joinState === "ended" ? <>
          {joinState === "unavailable" && <p className="text-sm text-slate-600">{deviceInvite
            ? "Volte ao dispositivo com o chat aberto e gere outro link, ou inicie um novo atendimento."
            : "Abra o convite recebido no WhatsApp ou inicie um novo atendimento."}</p>}
          <Link href={startNewPath} className="text-sm font-medium text-primary underline underline-offset-4">
            Iniciar outro atendimento
          </Link>
        </> : <>
          <p className="text-sm text-slate-600">{deviceInvite
            ? "Ao continuar aqui, o chat será desconectado no dispositivo anterior."
            : "Escreva suas próximas mensagens pelo chat."}</p>
          <Button className="min-h-10" onClick={acceptInvitation} disabled={!site || joinState === "busy"}>
            {joinState === "busy" ? "Abrindo chat…" : "Continuar atendimento"}
          </Button>
        </>}
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    </section> : <>
    <div className="flex max-h-[60dvh] min-h-32 flex-1 flex-col gap-2 overflow-y-auto px-4 py-4" role="log" aria-label="Mensagens">
      {site && !entries.length && <p className="text-sm text-slate-600">
        {join ? "Escreva uma mensagem para continuar o atendimento." : "Escreva uma mensagem para iniciar o atendimento."}
      </p>}
      {entries.map((entry) => <div key={entry.id}
        className={`max-w-[85%] whitespace-pre-wrap break-words rounded-lg px-3 py-2 text-sm ${entry.direction === "visitor"
          ? "self-end bg-blue-50 text-blue-950" : "self-start bg-slate-100 text-slate-900"}`}>
        <span className="sr-only">{entry.direction === "visitor" ? "Você" : "Atendente"}</span>
        {entry.content}
        {entry.attachment_name && <div className="flex items-start gap-2 [overflow-wrap:anywhere]">
          <FileText className="mt-0.5 size-4 shrink-0" aria-hidden />
          {entry.attachment_downloadable && token && !closed
            ? <button type="button" className="min-w-0 rounded-sm text-left underline underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2 disabled:opacity-60"
                disabled={downloading !== null} aria-busy={downloading === entry.id}
                onClick={() => { if (entry.attachment_name) void downloadAttachment(entry.id, entry.attachment_name); }}>
                {downloading === entry.id ? "Baixando" : "Baixar"} {entry.attachment_name}
              </button>
            : <span>{entry.attachment_name}</span>}
        </div>}
      </div>)}
      <div ref={bottom} />
    </div>
    {join && verified && token && !closed && <BookingRequests key={token} base={base} token={token} />}
    {join && verified && token && !closed && requests.length > 0 && (
      <section className="grid gap-2 border-t border-border px-4 py-3" aria-labelledby="requested-documents-heading">
        <h2 id="requested-documents-heading" className="text-sm font-semibold">Documentos solicitados</h2>
        <p className="text-xs text-muted">PDF, PNG ou JPEG de até 5 MB por documento.</p>
        <ul className="divide-y divide-border">
          {requests.map((item) => <li key={item.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
            <span className="min-w-0 text-sm [overflow-wrap:anywhere]">{item.title}</span>
            {item.status === "received" ? <span className="text-xs font-medium text-slate-700">Recebido</span> :
              <Button type="button" size="sm" variant="outline" disabled={sending || !!deviceAction || !!attachment}
                aria-label={`Anexar ${item.title}`} onClick={() => {
                  requestedFile.current = item;
                  fileInput.current?.click();
                }}>Anexar documento</Button>}
          </li>)}
        </ul>
      </section>
    )}
    {join && verified && token && <details className="border-t border-border px-4 py-2">
      <summary className="w-fit cursor-pointer rounded-sm py-1 text-sm font-medium focus-visible:outline-2 focus-visible:outline-offset-2">
        {closed ? "Opções da sessão" : "Trocar de dispositivo"}
      </summary>
      <div className="grid gap-3 pb-2 pt-1">
        {!closed && <>
          <p className="text-sm text-slate-600">Abra o link no outro dispositivo em até 5 minutos. Depois de usado, ele desconecta o chat aqui.</p>
          {handoff && <label className="grid min-w-0 gap-1 text-sm font-medium">
            Link de uso único
            <Input value={handoff.url} readOnly onFocus={(event) => event.currentTarget.select()} />
          </label>}
        </>}
        <div className="flex flex-wrap gap-2">
          {!closed && <Button type="button" size="sm" variant="outline" disabled={!!deviceAction || sending} onClick={createHandoff}>
            {deviceAction === "creating" ? "Gerando…" : handoff ? "Gerar outro link" : "Gerar link de transferência"}
          </Button>}
          {!closed && handoff && <Button type="button" size="sm" variant="outline" onClick={copyHandoff}>
            {copied ? "Link copiado" : "Copiar link"}
          </Button>}
          <Button type="button" size="sm" variant="ghost" disabled={!!deviceAction || sending} onClick={logout}>
            {deviceAction === "leaving" ? "Saindo…" : "Sair deste chat"}
          </Button>
        </div>
      </div>
    </details>}
    {error && <p role="alert" className="px-4 pb-2 text-sm text-danger">{error}</p>}
    {status && <p role="status" className="sr-only">{status}</p>}
    {closed ? <div className="grid gap-2 border-t border-border p-4">
      <p className="text-sm">Atendimento encerrado.</p>
      {join ? <Link href={startNewPath} className="text-sm font-medium text-primary underline underline-offset-4">
        Iniciar outra conversa
      </Link> : <Button size="sm" onClick={() => {
        try { sessionStorage.removeItem(savedSession); } catch { /* No storage. */ }
        setToken(""); setClosed(false); setEntries([]); setStatus("");
      }}>Iniciar outra conversa</Button>}
    </div> : site && <form className="grid gap-2 border-t border-border p-4" onSubmit={send}>
      {!token && <label className="grid gap-1 text-sm font-medium">Seu nome (opcional)<Input name="name" maxLength={100} /></label>}
      {!token && !join && !!site.lead_capture_fields?.length && <fieldset className="grid gap-2" disabled={sending}>
        <label className="flex items-start gap-2 py-1 text-sm">
          <input type="checkbox" className="mt-1 size-4 shrink-0 accent-primary" checked={shareContact}
            onChange={(event) => setShareContact(event.target.checked)} />
          Quero compartilhar meus dados para receber um retorno (opcional)
        </label>
        {shareContact && site.lead_capture_fields.includes("email") && <label className="grid gap-1 text-sm font-medium">
          E-mail <Input name="email" type="email" autoComplete="email" maxLength={254} />
        </label>}
        {shareContact && site.lead_capture_fields.includes("phone") && <label className="grid gap-1 text-sm font-medium">
          Telefone <Input name="phone" type="tel" autoComplete="tel" maxLength={30} />
        </label>}
      </fieldset>}
      {attachment ? <div className="flex items-center gap-2 rounded-md border border-border p-2 text-sm">
        <FileText className="size-4 shrink-0" aria-hidden />
        <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
          {attachment.file.name}
          {attachment.request && <span className="block text-xs text-muted">{attachment.request.title}</span>}
        </span>
        <Button size="icon" variant="ghost" type="button" disabled={sending} aria-label="Remover anexo" onClick={() => setAttachment(null)}>
          <X className="size-4" aria-hidden />
        </Button>
      </div> : <label className="grid gap-1 text-sm font-medium">Mensagem
        <Textarea required rows={3} maxLength={2000} value={message} onChange={(event) => setMessage(event.target.value)} />
      </label>}
      {token && <input type="file" hidden ref={fileInput} onChange={chooseAttachment} accept=".pdf,.png,.jpg,.jpeg,image/jpeg,image/png,application/pdf" />}
      <div className="flex flex-wrap justify-end gap-2">
        {token && !attachment && <Button size="sm" variant="ghost" type="button" disabled={sending}
          onClick={() => {
            requestedFile.current = null;
            fileInput.current?.click();
          }}><Paperclip className="size-4" aria-hidden /> Anexar</Button>}
        <Button size="sm" type="submit" loading={sending} disabled={!!deviceAction || !(message.trim() || attachment)}>
          <Send className="size-4" aria-hidden /> {attachment?.request ? "Enviar documento" : attachment ? "Enviar anexo" : "Enviar"}
        </Button>
      </div>
    </form>}
    </>}
  </main>;
}
