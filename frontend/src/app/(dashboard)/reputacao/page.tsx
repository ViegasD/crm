"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { ArrowUpRight, Plus, Settings2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import api, { assistApi, reputationApi, workspacesApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";
import type { GoogleReviewLocation, ReplyStatus, Review, ReviewProvider, ReviewReply } from "@/types/reputation";
import type { Membership } from "@/types/workspace";
import { ReclameAquiSetup } from "./reclame-aqui-setup";
import { ReclameAquiModeration } from "./reclame-aqui-moderation";

const providers = { google_business: "Google Business Profile", reclame_aqui: "Reclame Aqui" };
const statuses: Record<ReplyStatus, string> = {
  draft: "Rascunho", approved: "Aprovada", publishing: "Publicação em andamento", unknown: "Sem confirmação",
  failed: "Falha no envio", submitted: "Enviada para análise do Google", published: "Publicada",
  provider_rejected: "Recusada pelo Google", published_manually: "Publicação externa confirmada pela equipe",
};

export default function ReputationPage() {
  const { currentWorkspace, user } = useAuthStore();
  return currentWorkspace && <ReputationInbox key={currentWorkspace.id} workspaceId={currentWorkspace.id} userId={user?.id} />;
}

function ReputationInbox({ workspaceId, userId }: { workspaceId: string; userId?: string }) {
  const [items, setItems] = useState<Review[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [provider, setProvider] = useState<ReviewProvider | "">("");
  const [form, setForm] = useState<"import" | "google" | "hugme" | null>(null);
  const [role, setRole] = useState<Membership["role"]>();
  const [assistAvailable, setAssistAvailable] = useState(false);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    let live = true;
    if (userId) void workspacesApi.listMembers(workspaceId).then(({ data }) => {
      if (live) setRole((data as Membership[]).find((member) => member.userId === userId)?.role);
    }).catch(() => undefined);
    return () => { live = false; };
  }, [workspaceId, userId]);

  useEffect(() => {
    let current = true;
    void assistApi.status(workspaceId).then(({ data }) => {
      if (current) setAssistAvailable(data.available === true);
    }).catch(() => undefined);
    return () => { current = false; };
  }, [workspaceId]);

  const refresh = useCallback(async (source: ReviewProvider | "", offset = 0, consulted: Review[] = []) => {
    setLoading(true);
    setError("");
    try {
      const { data } = await reputationApi.list(workspaceId, source || undefined, offset);
      const live = new Map(consulted.map((item) => [item.id, item]));
      const listed = data.items.map((item) => live.get(item.id) ?? item);
      setItems((previous) => offset ? [...previous, ...listed] : listed);
      setNextOffset(data.nextOffset);
    } catch (reason) {
      setError(flowError(reason, "Não foi possível carregar as avaliações."));
    } finally { setLoading(false); }
  }, [workspaceId]);

  useEffect(() => { void refresh(""); }, [refresh]);

  function updateReview(value: Review, select = false) {
    setItems((previous) => previous.some((item) => item.id === value.id)
      ? previous.map((item) => item.id === value.id ? value : item)
      : [value, ...previous]);
    if (select) {
      setSelected(value.id);
      setProvider("");
      setForm(null);
    }
  }

  const canReview = role === "admin" || role === "supervisor";
  const active = items.find((item) => item.id === selected);
  return <div className="h-full overflow-y-auto">
    <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-white px-4 py-3 sm:px-6">
      <h1 className="text-base font-semibold">Reputação</h1>
      <div className="flex flex-wrap gap-2">
        {canReview && <Button variant="outline" size="sm" aria-expanded={form === "google"}
          onClick={() => setForm(form === "google" ? null : "google")}><Settings2 className="size-4" /> Google</Button>}
        {canReview && <Button variant="outline" size="sm" aria-expanded={form === "hugme"}
          onClick={() => setForm(form === "hugme" ? null : "hugme")}><Settings2 className="size-4" /> Reclame AQUI</Button>}
        <Button size="sm" aria-expanded={form === "import"} onClick={() => setForm(form === "import" ? null : "import")}>
          <Plus className="size-4" /> Registrar avaliação
        </Button>
      </div>
    </header>
    <div className="mx-auto grid max-w-6xl gap-4 p-4 sm:p-6">
      {form === "import" && <ManualReviewForm workspaceId={workspaceId} onImported={(value) => {
        void refresh("");
        updateReview(value, true);
      }} />}
      {form === "google" && canReview && <GoogleSetup workspaceId={workspaceId} admin={role === "admin"} onSync={() => void refresh(provider)} />}
      {form === "hugme" && canReview && <ReclameAquiSetup workspaceId={workspaceId} admin={role === "admin"}
        onSync={(consulted) => { setProvider("reclame_aqui"); setSelected(null); void refresh("reclame_aqui", 0, consulted); }} />}
      <div className="grid min-w-0 items-start gap-4 lg:grid-cols-[minmax(230px,1fr)_minmax(0,2fr)]">
        <section aria-label="Avaliações" className="grid min-w-0 gap-2">
          <Select value={provider} aria-label="Filtrar por plataforma" className="w-auto justify-self-start" disabled={loading}
            onChange={(event) => {
              const value = event.target.value as ReviewProvider | "";
              setProvider(value); setSelected(null); void refresh(value);
            }}>
            <option value="">Todas as plataformas</option>
            {Object.entries(providers).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </Select>
          {loading && <p role="status" className="text-sm text-muted">Carregando avaliações…</p>}
          {error && <p role="alert" className="text-sm text-danger">{error}</p>}
          {!loading && !error && items.length === 0 && <p className="text-sm text-muted">Nenhuma avaliação nesta lista.</p>}
          <ul className="divide-y divide-border overflow-hidden rounded-md border border-border bg-white empty:hidden">
            {items.map((item) => <li key={item.id}>
              <button type="button" onClick={() => setSelected(item.id)} aria-pressed={selected === item.id}
                className="grid w-full gap-1 px-3 py-3 text-left text-sm hover:bg-surface-2 aria-pressed:bg-surface-2">
                <span className="break-words font-medium">{item.title || item.authorName || (item.provider === "reclame_aqui" && item.source === "official_api"
                  ? `Reclamação #${item.externalId}` : providers[item.provider])}</span>
                <span className="text-xs text-muted">{item.rating !== null ? `${item.rating}/${item.ratingScale} · ` : ""}
                  {item.reply ? statuses[item.reply.status] : "Sem resposta no CRM"}</span>
              </button>
            </li>)}
          </ul>
          {nextOffset !== null && <Button size="sm" variant="outline" loading={loading} onClick={() => void refresh(provider, nextOffset)}>
            Carregar mais avaliações
          </Button>}
        </section>
        {active && <ReviewPanel key={active.id} workspaceId={workspaceId} initial={active} canReview={canReview}
          assistAvailable={assistAvailable}
          onChange={(item) => updateReview(item)} />}
      </div>
    </div>
  </div>;
}

function ManualReviewForm({ workspaceId, onImported }: { workspaceId: string; onImported: (review: Review) => void }) {
  const [provider, setProvider] = useState<ReviewProvider>("reclame_aqui");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const value = (key: string) => String(form.get(key) ?? "").trim();
    setBusy(true);
    setError("");
    try {
      const url = new URL(value("url"));
      url.hash = "";
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(url.href));
      const key = Array.from(new Uint8Array(digest), (part) => part.toString(16).padStart(2, "0")).join("");
      const { data } = await reputationApi.importReview(workspaceId, {
        provider, source_url: url.href, external_id: value("id") || key,
        title: value("title") || undefined, content: value("content") || undefined,
        rating: value("rating") ? Number(value("rating")) : undefined,
      });
      onImported(data);
    } catch (reason) {
      setError(flowError(reason, "Não foi possível registrar a avaliação. Confira o link e os campos informados."));
    } finally { setBusy(false); }
  }

  return <form onSubmit={submit} className="grid gap-3 rounded-md border border-border bg-white p-4 text-sm">
    <div className="grid gap-3 sm:grid-cols-2">
      <label className="grid gap-1">Plataforma<Select value={provider} onChange={(event) => setProvider(event.target.value as ReviewProvider)}>
        {Object.entries(providers).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </Select></label>
      <label className="grid gap-1">Link da avaliação<Input name="url" type="url" required maxLength={2048} /></label>
      <label className="grid gap-1">Título (opcional)<Input name="title" maxLength={240} /></label>
      <label className="grid gap-1">Nota (opcional)
        <Input key={provider} name="rating" type="number" step={1} min={provider === "google_business" ? 1 : 0}
          max={provider === "google_business" ? 5 : 10} />
      </label>
    </div>
    <label className="grid gap-1">Conteúdo (opcional)<Textarea name="content" rows={3} maxLength={16000} /></label>
    {error && <p role="alert" className="text-danger">{error}</p>}
    <Button type="submit" size="sm" className="justify-self-start" loading={busy}>Registrar avaliação</Button>
  </form>;
}

function ReviewPanel({ workspaceId, initial, canReview, assistAvailable, onChange }: {
  workspaceId: string; initial: Review; canReview: boolean; assistAvailable: boolean; onChange: (item: Review) => void;
}) {
  const [review, setReview] = useState(initial);
  const [content, setContent] = useState(initial.reply?.content ?? "");
  const [busy, setBusy] = useState(false);
  const [suggesting, setSuggesting] = useState(false);
  const [hasSuggestion, setHasSuggestion] = useState(false);
  const [error, setError] = useState("");
  const [confirm, setConfirm] = useState<"publish" | "confirm-external" | null>(null);
  const [loadingSource, setLoadingSource] = useState(initial.source === "official_api");

  useEffect(() => {
    let current = true;
    if (initial.source === "official_api") {
      void reputationApi.detail(workspaceId, initial.id).then(({ data }) => {
        if (current) { setReview(data); setContent(data.reply?.content ?? ""); }
      }).catch(() => { if (current) setError("Não foi possível consultar a fonte original."); })
        .finally(() => { if (current) setLoadingSource(false); });
    }
    return () => { current = false; };
  }, [initial.id, initial.source, workspaceId]);

  async function mutate(operation: () => Promise<ReviewReply | null>) {
    setBusy(true);
    setError("");
    try {
      const reply = await operation();
      const next = { ...review, reply, complaint: reply?.verifiedComplaint ?? review.complaint };
      setReview(next);
      setContent(reply?.content ?? "");
      setHasSuggestion(false);
      onChange(next);
      setConfirm(null);
    } catch (reason) {
      setError(flowError(reason, "Não foi possível concluir a operação. Reabra a avaliação para conferir o estado."));
    } finally { setBusy(false); }
  }

  const saved = review.reply;
  const status = saved?.status;
  const editable = !saved || status === "draft" || status === "approved" || status === "failed";
  const dirty = content.trim() !== (saved?.content ?? "");
  const pending = busy || suggesting;
  const directPublish = review.provider === "google_business" && review.source === "official_api";
  const checksHugMe = review.provider === "reclame_aqui" && review.source === "official_api";
  const canSuggest = assistAvailable && editable && !loadingSource && !review.providerReply && (
    (directPublish && review.contentState === "live" && Boolean(review.content?.trim())) ||
    (review.complaint?.statusId === 5 && Boolean(review.content?.trim() || review.title?.trim())) ||
    (review.source === "manual" && Boolean(review.content?.trim() || review.title?.trim()))
  );
  const action = (intent: "approve" | "publish" | "confirm-external" | "reconcile") => saved &&
    void mutate(async () => (await reputationApi.review(workspaceId, review.id, saved.revision, intent)).data);

  async function suggest() {
    setSuggesting(true);
    setError("");
    try {
      const { data } = await api.post<{ text: string }>(
        `/api/v1/workspaces/${workspaceId}/reputation/reviews/${review.id}/reply/suggest`, { confirmed: true },
        { timeout: 55_000 },
      );
      setContent(data.text);
      setHasSuggestion(true);
    } catch (reason) {
      setError(flowError(reason, "Não foi possível gerar a sugestão. Tente novamente."));
    } finally { setSuggesting(false); }
  }

  return <section aria-label="Avaliação selecionada" className="space-y-4 rounded-md border border-border bg-white p-4">
    <div className="space-y-1">
      <p className="text-xs text-muted">{providers[review.provider]} · {review.source === "manual" ? "Registro manual" : "API oficial"}</p>
      <h2 className="break-words text-base font-semibold">{review.title || review.authorName || "Avaliação"}</h2>
      {review.rating !== null && <p className="text-sm">{review.rating} de {review.ratingScale}</p>}
      {review.reviewedAt && <time dateTime={review.reviewedAt} className="text-xs text-muted">{new Date(review.reviewedAt).toLocaleString("pt-BR")}</time>}
      {loadingSource && <p role="status" className="text-sm text-muted">Consultando a fonte da avaliação…</p>}
      {review.contentState === "unavailable" && <p className="text-sm text-muted">O conteúdo original está indisponível agora.</p>}
      {review.complaint && <p className="text-xs text-slate-600 [overflow-wrap:anywhere]">
        ID no Reclame AQUI {review.complaint.publicId}{review.complaint.status ? ` · ${review.complaint.status}` : ""}
      </p>}
      {review.content && <p className="whitespace-pre-wrap text-sm [overflow-wrap:anywhere]">{review.content}</p>}
      <a href={review.sourceUrl ?? review.providerConsoleUrl} target="_blank" rel="noopener noreferrer"
        className="inline-flex items-center gap-1 text-sm text-primary hover:underline">Abrir no provedor <ArrowUpRight className="size-3.5" /></a>
    </div>
    {review.providerReply?.content && <div className="rounded-md bg-surface-2 p-3 text-sm">
      <p className="mb-1 text-xs font-medium text-muted">Resposta que consta no Google</p>
      <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{review.providerReply.content}</p>
    </div>}
    {!!review.complaint?.interactions.length && <section aria-label="Interações públicas" className="border-t border-border pt-3">
      <h3 className="text-sm font-semibold">Interações públicas</h3>
      <ul className="mt-1 divide-y divide-border">
        {review.complaint.interactions.map((item) => <li key={item.id} className="space-y-1 py-2 text-sm">
          <div className="flex flex-wrap items-baseline gap-x-2">
            <span className="font-medium">{item.type === "company" ? "Resposta da empresa"
              : item.type === "evaluation" ? "Avaliação do consumidor" : "Manifestação do consumidor"}</span>
            {item.createdAt && <time dateTime={item.createdAt} className="text-xs text-slate-600">
              {new Date(item.createdAt).toLocaleString("pt-BR")}
            </time>}
          </div>
          <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{item.text}</p>
        </li>)}
      </ul>
    </section>}
    {!loadingSource && (review.complaint || review.moderationRequest) &&
      <ReclameAquiModeration workspaceId={workspaceId} review={review} canReview={canReview} />}
    <div className="space-y-2 border-t border-border pt-3">
      <p className="text-sm font-medium">{status ? statuses[status] : "Resposta pública"}</p>
      <Textarea aria-label="Texto da resposta pública" value={content} rows={4} maxLength={4096}
        disabled={loadingSource || !editable || pending} onChange={(event) => { setContent(event.target.value); setConfirm(null); }} />
      <div role="status" className="text-sm text-muted empty:hidden">{suggesting ? "Gerando sugestão…" : hasSuggestion
        ? "Revise e edite a sugestão antes de salvar o rascunho." : null}</div>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      <div className="flex flex-wrap gap-2">
        {canSuggest && !confirm && !hasSuggestion && <Button variant="outline" size="sm" disabled={pending || dirty}
          onClick={() => void suggest()}>Sugerir com IA</Button>}
        {hasSuggestion && <Button variant="ghost" size="sm" disabled={pending} onClick={() => {
          setContent(saved?.content ?? ""); setHasSuggestion(false);
        }}>Descartar sugestão</Button>}
        {editable && <Button variant="outline" size="sm" disabled={!dirty || !content.trim() || loadingSource || pending}
          onClick={() => void mutate(async () => (await reputationApi.draft(workspaceId, review.id, content, saved?.revision ?? null)).data)}>
          Salvar rascunho
        </Button>}
        {status === "draft" && saved && !hasSuggestion && <Button variant="ghost" size="sm" disabled={pending} onClick={() => void mutate(async () => {
          await reputationApi.discard(workspaceId, review.id, saved.revision); return null;
        })}>Descartar rascunho</Button>}
        {canReview && !dirty && !hasSuggestion && status === "draft" && <Button size="sm" disabled={pending} onClick={() => action("approve")}>Aprovar resposta</Button>}
        {canReview && !dirty && !hasSuggestion && status === "approved" && !confirm && <Button size="sm" disabled={pending}
          onClick={() => setConfirm(directPublish ? "publish" : "confirm-external")}>
          {directPublish ? "Publicar no Google" : checksHugMe ? "Conferir publicação" : "Registrar publicação externa"}
        </Button>}
        {canReview && status && ["publishing", "unknown", "submitted"].includes(status) && directPublish &&
          <Button size="sm" variant="outline" disabled={busy} onClick={() => action("reconcile")}>Consultar publicação</Button>}
      </div>
      {confirm && <div className="space-y-2 rounded-md border border-border bg-surface-2 p-3">
        <p className="text-sm">{confirm === "publish" ? "A resposta será enviada ao Google para publicação."
          : checksHugMe ? "Publique o texto aprovado no portal. O CRM vai procurar a resposta no histórico da reclamação."
          : "Confirme somente depois de publicar esta resposta no site do provedor."}</p>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" loading={busy} onClick={() => action(confirm)}>{checksHugMe ? "Consultar histórico" : "Confirmar"}</Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => setConfirm(null)}>Voltar</Button>
        </div>
      </div>}
    </div>
  </section>;
}

function GoogleSetup({ workspaceId, admin, onSync }: { workspaceId: string; admin: boolean; onSync: () => void }) {
  const [locations, setLocations] = useState<GoogleReviewLocation[]>([]);
  const [continuation, setContinuation] = useState<Record<string, string | null>>({});
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    const { data } = await reputationApi.locations(workspaceId);
    setLocations(data);
  }, [workspaceId]);

  useEffect(() => { void load().catch(() => setError("Não foi possível carregar as conexões.")); }, [load]);

  async function run(task: () => Promise<void>, fallback: string) {
    setBusy(true);
    setNotice("");
    setError("");
    try { await task(); }
    catch (reason) { setError(flowError(reason, fallback)); }
    finally { setBusy(false); }
  }

  function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const field = (key: string) => String(form.get(key) ?? "").trim();
    void run(async () => {
      await reputationApi.connect(workspaceId, field("location"), {
        account_id: field("account"), client_id: field("client"), client_secret: field("secret"), refresh_token: field("refresh"),
      });
      element.reset();
      await load();
      setNotice("Local conectado.");
    }, "O Google não confirmou o vínculo. Confira as permissões e as credenciais.");
  }

  return <section aria-label="Conexões do Google Business Profile" className="space-y-3 rounded-md border border-border bg-white p-4">
    <h2 className="text-sm font-semibold">Locais do Google Business Profile</h2>
    {locations.map((location) => <div key={location.locationId} className="flex flex-wrap items-center gap-2 border-b border-border pb-2 text-sm">
      <p className="mr-auto">Local {location.locationId} · {location.connected ? "Conectado" : "Desconectado"}</p>
      {location.connected && <>
        <Button variant="outline" size="sm" disabled={busy} onClick={() => void run(async () => {
          const { data } = await reputationApi.sync(workspaceId, location.locationId, continuation[location.locationId] ?? undefined);
          setContinuation((value) => ({ ...value, [location.locationId]: data.nextPageToken }));
          setNotice(`${data.items.length} avaliações consultadas.`);
          onSync();
        }, "Não foi possível sincronizar o local.")}>
          {continuation[location.locationId] ? "Próxima página" : "Sincronizar"}
        </Button>
        {admin && <Button variant="ghost" size="sm" disabled={busy} onClick={() => void run(async () => {
          await reputationApi.disconnect(workspaceId, location.locationId);
          setContinuation((value) => ({ ...value, [location.locationId]: null }));
          await load();
        }, "Não foi possível desconectar o local.")}>Desconectar</Button>}
      </>}
    </div>)}
    {admin && <form onSubmit={connect} className="grid gap-3 text-sm sm:grid-cols-2">
      <label className="grid gap-1">ID da conta<Input name="account" required inputMode="numeric" pattern="[0-9]+" maxLength={32} /></label>
      <label className="grid gap-1">ID do local<Input name="location" required inputMode="numeric" pattern="[0-9]+" maxLength={32} /></label>
      <label className="grid gap-1">ID do cliente OAuth<Input name="client" required maxLength={4096} autoComplete="off" /></label>
      <label className="grid gap-1">Segredo OAuth<Input name="secret" type="password" required maxLength={4096} autoComplete="off" /></label>
      <label className="grid gap-1 sm:col-span-2">Refresh token<Input name="refresh" type="password" required maxLength={4096} autoComplete="off" /></label>
      <Button type="submit" size="sm" className="justify-self-start" loading={busy}>Conectar local</Button>
    </form>}
    {notice && <p role="status" className="text-sm">{notice}</p>}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
  </section>;
}
