"use client";

import { isAxiosError } from "axios";
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";
import api, { contactsApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";

type Kind = "export" | "anonymize" | "group_erase";
type Status = "pending" | "verified" | "erasing" | "completed" | "rejected";
type Consent = "unrecorded" | "granted" | "withdrawn";
type Action = "verify" | "reject" | "export" | "anonymize" | "anonymize-group";
type ExportFormat = "zip" | "json";
type GroupScope = { scope: string; groups: number; messages: number; tasks: number; attachments: number };

type Match = { id: string; name: string };
type Subject = { contactId: string; consent: Consent; retentionHold: boolean; anonymizedAt: string | null };
type RequestRow = Subject & {
  id: string; kind: Kind; status: Status; createdAt: string; contactName?: string | null;
  attachmentPurge: { total: number; removed: number; issues: string[] } | null;
};
type AuditRow = {
  id: string;
  action: string;
  userId: string | null;
  createdAt: string;
  changes: { consent?: Consent; retentionHold?: boolean; groups?: number; messages?: number; tasks?: number };
};

const kinds: Record<Kind, string> = {
  export: "Exportação", anonymize: "Anonimização do cadastro", group_erase: "Anonimização em grupos",
};
const statuses: Record<Status, string> = {
  pending: "Identidade pendente", verified: "Identidade verificada", erasing: "Remoção de anexos em andamento",
  completed: "Concluída", rejected: "Encerrada",
};
const consents: Record<Consent, string> = { unrecorded: "Sem registro", granted: "Concedido", withdrawn: "Revogado" };
const actions: Record<Action, string> = {
  verify: "Confirmar identidade", reject: "Encerrar", export: "Gerar exportação",
  anonymize: "Anonimizar", "anonymize-group": "Conferir mensagens",
};
const auditActions: Record<string, string> = {
  "privacy.request_created": "Solicitação criada",
  "privacy.request_verified": "Identidade verificada",
  "privacy.request_rejected": "Solicitação encerrada",
  "privacy.export_downloaded": "Exportação gerada",
  "privacy.subject_updated": "Consentimento ou retenção alterados",
  "privacy.subject_anonymized": "Cadastro anonimizado",
  "privacy.attachments_removed": "Remoção dos anexos confirmada",
  "privacy.group_messages_anonymized": "Mensagens de grupo anonimizadas",
};
const purgeIssues: Record<string, string> = {
  storage_unavailable: "O armazenamento está indisponível. O CRM tentará novamente.",
  storage_denied: "O armazenamento recusou a remoção. Verifique permissões ou retenção do arquivo.",
  storage_changed: "O destino do armazenamento mudou. Revise a conexão original.",
  locator_invalid: "A referência ao arquivo precisa de revisão.",
  shared_reference: "Outro atendimento ou resposta rápida ainda usa o arquivo.",
  unknown_versioning: "A configuração de versões do armazenamento precisa de revisão.",
};
const pageSize = 20;

function localDate(value: string) {
  return new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "short" }).format(new Date(value));
}

function downloadExport(file: Blob, id: string, format: ExportFormat) {
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = `crm-privacy-${id}.${format}`;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function actionError(error: unknown) {
  if (isAxiosError(error) && error.response?.data instanceof Blob) {
    try {
      const body = JSON.parse(await error.response.data.text());
      if (typeof body.detail === "string") return body.detail;
    } catch {
      // A proxy error may return a non-JSON body.
    }
  }
  return flowError(error, "Não foi possível concluir esta ação.");
}

export function PrivacyTab() {
  const workspaceId = useAuthStore((state) => state.currentWorkspace?.id);
  return workspaceId ? <WorkspacePrivacy key={workspaceId} workspaceId={workspaceId} /> : null;
}

function WorkspacePrivacy({ workspaceId }: { workspaceId: string }) {
  const root = `/api/v1/workspaces/${workspaceId}/privacy`;
  const [rows, setRows] = useState<RequestRow[]>([]);
  const [audit, setAudit] = useState<AuditRow[]>([]);
  const [status, setStatus] = useState<Status | "">("");
  const [offset, setOffset] = useState(0);
  const [auditOffset, setAuditOffset] = useState(0);
  const [auditLoading, setAuditLoading] = useState(false);
  const [showAudit, setShowAudit] = useState(false);
  const [auditRequest, setAuditRequest] = useState("");
  const [search, setSearch] = useState("");
  const [matches, setMatches] = useState<Match[]>([]);
  const [searched, setSearched] = useState(false);
  const [contact, setContact] = useState<Match | null>(null);
  const [subject, setSubject] = useState<Subject | null>(null);
  const [kind, setKind] = useState<Kind>("export");
  const [confirming, setConfirming] = useState<{ id: string; action: Action } | null>(null);
  const [includeGroups, setIncludeGroups] = useState(false);
  const [groupPhone, setGroupPhone] = useState("");
  const [groupScope, setGroupScope] = useState<GroupScope | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadRequests = useCallback((signal?: AbortSignal) => api.get<RequestRow[]>(root + "/requests", {
    params: { status: status || undefined, offset, limit: pageSize }, signal,
  }), [root, status, offset]);
  const loadAudit = useCallback((signal?: AbortSignal) => api.get<AuditRow[]>(root + "/audit", {
    params: { request_id: auditRequest || undefined, offset: auditOffset, limit: pageSize }, signal,
  }), [root, auditRequest, auditOffset]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setListError("");
    loadRequests(controller.signal).then(({ data }) => setRows(data)).catch((failure) => {
      if (!controller.signal.aborted) setListError(flowError(failure, "Não foi possível carregar as solicitações."));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [loadRequests]);

  useEffect(() => {
    if (!showAudit) return;
    const controller = new AbortController();
    setAuditLoading(true);
    loadAudit(controller.signal).then(({ data }) => setAudit(data)).catch((failure) => {
      if (!controller.signal.aborted) {
        setAudit([]);
        setListError(flowError(failure, "Não foi possível carregar a auditoria."));
      }
    }).finally(() => {
      if (!controller.signal.aborted) setAuditLoading(false);
    });
    return () => controller.abort();
  }, [showAudit, loadAudit]);

  async function perform(action: () => Promise<void>, success?: string) {
    if (busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
      if (success) setNotice(success);
    } catch (failure) {
      setError(await actionError(failure));
    } finally {
      setBusy(false);
    }
  }

  async function refresh() {
    try {
      const response = await loadRequests();
      setRows(response.data);
      if (showAudit) setAudit((await loadAudit()).data);
    } catch {
      setListError("A ação foi registrada. Atualize a página para ver a lista.");
    }
  }

  function searchContact(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void perform(async () => {
      const { data } = await contactsApi.list(workspaceId, { search: search.trim(), page_size: 20 });
      setMatches(data.items);
      setSearched(true);
    });
  }

  function choose(match: Match) {
    void perform(async () => {
      const { data } = await api.get<Subject>(root + "/subjects/" + match.id);
      setSubject(data);
      setContact(match);
    });
  }

  function addRequest(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!contact) return;
    void perform(async () => {
      await api.post(root + "/requests", { contact_id: contact.id, kind });
      await refresh();
    }, "Solicitação registrada.");
  }

  function changeSubject(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!contact) return;
    const values = new FormData(event.currentTarget);
    void perform(async () => {
      const { data } = await api.patch<Subject>(root + "/subjects/" + contact.id, {
        consent: values.get("consent"), retention_hold: values.get("hold") === "on",
      });
      setSubject(data);
      await refresh();
    }, "Controle do titular atualizado.");
  }

  function submitGroupErase(event: FormEvent<HTMLFormElement>, id: string) {
    event.preventDefault();
    const path = `${root}/requests/${id}`;
    const confirmedGroupPhone = groupPhone;
    if (!groupScope) {
      void perform(async () => {
        const { data } = await api.post<GroupScope>(path + "/group-scope", {
          confirmed_group_phone: confirmedGroupPhone,
        });
        setGroupScope(data);
      });
      return;
    }
    void perform(async () => {
      try {
        await api.post(path + "/anonymize-group", {
          confirmed: true, scope: groupScope.scope, confirmed_group_phone: confirmedGroupPhone,
        });
      } catch (failure) {
        if (isAxiosError(failure) && failure.response?.status === 409) setGroupScope(null);
        throw failure;
      }
      setConfirming(null);
      setGroupScope(null);
      setGroupPhone("");
      await refresh();
    }, "Solicitação atualizada.");
  }

  function execute(id: string, action: Exclude<Action, "anonymize-group">, options?: { format: ExportFormat; groupPhone?: string }) {
    const path = `${root}/requests/${id}/${action}`;
    void perform(async () => {
      if (action === "export") {
        const format = options?.format ?? "zip";
        const { data } = await api.post<Blob>(path, {
          confirmed_group_phone: options?.groupPhone,
        }, { responseType: "blob", params: { format } });
        downloadExport(data, id, format);
      } else {
        const { data } = await api.post<RequestRow>(path, { confirmed: true });
        if (action === "anonymize" && contact?.id === data.contactId) setSubject(data);
      }
      setConfirming(null);
      await refresh();
    }, action === "export" ? "Exportação gerada." : "Solicitação atualizada.");
  }

  return (
    <section className="grid max-w-5xl gap-6">
      <div className="grid gap-1">
        <h2 className="font-semibold text-slate-900">Privacidade</h2>
        <p className="text-sm text-slate-600">Registre pedidos de titulares e confirme a identidade antes de agir.</p>
      </div>
      {error && <p className="text-sm text-danger" role="alert">{error}</p>}
      {notice && <p className="text-sm text-slate-700" role="status">{notice}</p>}

      <div className="grid gap-4 rounded-lg border border-border bg-white p-4">
        <h3 className="text-sm font-semibold">Titular e nova solicitação</h3>
        <form onSubmit={searchContact} className="flex flex-wrap items-end gap-2">
          <label className="grid min-w-44 flex-1 gap-1 text-sm font-medium">
            Nome do contato
            <Input value={search} onChange={(event) => setSearch(event.target.value)} maxLength={255} required />
          </label>
          <Button type="submit" variant="outline" disabled={busy || !search.trim()}>Buscar contato</Button>
        </form>
        {searched && matches.length === 0 && <p className="text-sm text-slate-600" role="status">Nenhum contato encontrado.</p>}
        {matches.length > 0 && <ul className="grid gap-1">
          {matches.map((match) => <li key={match.id}>
            <Button variant={contact?.id === match.id ? "secondary" : "ghost"} size="sm" disabled={busy}
              aria-pressed={contact?.id === match.id} onClick={() => choose(match)} className="h-auto max-w-full py-1.5">
              <span className="truncate">{match.name}</span>
              <span className="text-slate-600">{match.id.slice(0, 8)}</span>
            </Button>
          </li>)}
        </ul>}
        {contact && subject && <div className="grid gap-4 border-t border-border pt-4">
          <p className="break-words text-sm font-medium">{contact.name}</p>
          {subject.anonymizedAt ? <p className="text-sm text-slate-600">Cadastro anonimizado.</p> : <>
            <form key={subject.contactId + subject.consent + subject.retentionHold} onSubmit={changeSubject}
              className="flex flex-wrap items-end gap-3">
              <label className="grid min-w-40 gap-1 text-sm">Consentimento
                <Select name="consent" defaultValue={subject.consent}>
                  {Object.entries(consents).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </Select>
              </label>
              <label className="flex min-h-9 items-center gap-2 text-sm">
                <input name="hold" type="checkbox" defaultChecked={subject.retentionHold} /> Bloquear anonimização por retenção
              </label>
              <Button type="submit" variant="outline" disabled={busy}>Salvar controle</Button>
            </form>
            <form onSubmit={addRequest} className="flex flex-wrap items-end gap-2">
              <label className="grid min-w-40 gap-1 text-sm">Tipo de solicitação
                <Select value={kind} onChange={(event) => setKind(event.target.value as Kind)}>
                  {Object.entries(kinds).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </Select>
              </label>
              <Button type="submit" disabled={busy}>Registrar solicitação</Button>
            </form>
          </>}
        </div>}
      </div>

      <section className="grid gap-3" aria-labelledby="privacy-requests-title">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <h3 id="privacy-requests-title" className="text-sm font-semibold">Solicitações</h3>
          <label className="grid gap-1 text-sm">Situação
            <Select disabled={busy} value={status} onChange={(event) => {
              setStatus(event.target.value as Status | ""); setOffset(0); setConfirming(null);
            }}>
              <option value="">Todas</option>
              {Object.entries(statuses).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </Select>
          </label>
        </div>
        {listError && <p className="text-sm text-danger" role="alert">{listError}</p>}
        {loading && <p className="text-sm text-slate-600" role="status">Carregando solicitações…</p>}
        {!loading && rows.length === 0 && !listError && <p className="text-sm text-slate-600">Nenhuma solicitação nesta página.</p>}
        {!loading && rows.map((row) => <article key={row.id} className="grid gap-3 rounded-lg border border-border bg-white p-3">
          <div className="flex flex-wrap justify-between gap-2">
            <div className="grid gap-1">
              <p className="text-sm font-medium">{kinds[row.kind]} · {statuses[row.status]}</p>
              <p className="text-xs text-slate-600 [overflow-wrap:anywhere]" title={row.contactId}>
                {row.contactName ?? "Contato"} · {row.contactId.slice(0, 8)} · {localDate(row.createdAt)}
              </p>
              {row.retentionHold && <p className="text-xs font-medium text-slate-700">Retenção ativa</p>}
              {row.attachmentPurge && <div className="grid gap-1 text-xs text-slate-600">
                <p>{row.attachmentPurge.removed} de {row.attachmentPurge.total}{" "}
                  {row.attachmentPurge.total === 1 ? "anexo removido" : "anexos removidos"} do armazenamento.</p>
                {row.attachmentPurge.issues.map((issue) =>
                  <p key={issue}>{purgeIssues[issue] ?? "A remoção precisa de revisão."}</p>)}
              </div>}
            </div>
            <div className="flex flex-wrap items-start gap-2">
              {row.status === "pending" && <Button size="sm" variant="outline" disabled={busy}
                onClick={() => setConfirming({ id: row.id, action: "verify" })}>{actions.verify}</Button>}
              {row.status === "verified" && (row.kind === "export" ?
                <Button size="sm" variant="outline" disabled={busy || !!row.anonymizedAt}
                  aria-expanded={confirming?.id === row.id && confirming.action === "export"}
                  onClick={() => {
                    setIncludeGroups(false);
                    setConfirming({ id: row.id, action: "export" });
                  }}>{actions.export}</Button> :
                <Button size="sm" variant="outline" disabled={busy || row.retentionHold || !!row.anonymizedAt}
                  aria-expanded={confirming?.id === row.id}
                  onClick={() => {
                    setGroupPhone("");
                    setGroupScope(null);
                    setConfirming({ id: row.id, action: row.kind === "group_erase" ? "anonymize-group" : "anonymize" });
                  }}>{actions[row.kind === "group_erase" ? "anonymize-group" : "anonymize"]}</Button>)}
              {(row.status === "pending" || row.status === "verified") && <Button size="sm" variant="ghost" disabled={busy}
                onClick={() => setConfirming({ id: row.id, action: "reject" })}>{actions.reject}</Button>}
              {row.status === "erasing" && <Button size="sm" variant="outline" disabled={busy}
                onClick={() => void perform(refresh)}>Atualizar situação</Button>}
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => {
                setAuditRequest(row.id); setAuditOffset(0); setShowAudit(true);
              }}>Ver histórico</Button>
            </div>
          </div>
          {confirming?.id === row.id && confirming.action === "export" && (
            <form className="grid gap-3 border-t border-border pt-3" aria-label="Opções da exportação"
              onSubmit={(event) => {
                event.preventDefault();
                const data = new FormData(event.currentTarget);
                execute(row.id, "export", {
                  format: data.get("format") === "json" ? "json" : "zip",
                  groupPhone: includeGroups ? String(data.get("phone")) : undefined,
                });
              }}>
              <label className="grid max-w-xs gap-1 text-sm font-medium">Formato
                <Select name="format" defaultValue="zip" disabled={busy}>
                  <option value="zip">ZIP com anexos do CRM</option>
                  <option value="json">JSON com inventário dos anexos</option>
                </Select>
              </label>
              <label className="flex items-start gap-2 text-sm">
                <input type="checkbox" checked={includeGroups} disabled={busy} className="mt-1"
                  onChange={(event) => setIncludeGroups(event.target.checked)} />
                Incluir mensagens de grupo do titular
              </label>
              {includeGroups && <div className="grid gap-2 pl-5">
                <label className="grid max-w-xs gap-1 text-sm font-medium">Número do WhatsApp com código do país
                  <Input name="phone" inputMode="numeric" placeholder="Somente números" required disabled={busy}
                    pattern="[1-9][0-9]{7,14}" minLength={8} maxLength={15} />
                </label>
                <label className="flex items-start gap-2 text-sm">
                  <input type="checkbox" required disabled={busy} className="mt-1" />
                  Confirmei que este número pertencia ao titular durante o atendimento.
                </label>
              </div>}
              <div className="flex flex-wrap gap-2">
                <Button type="submit" size="sm" disabled={busy}>{busy ? "Gerando…" : "Baixar exportação"}</Button>
                <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancelar</Button>
              </div>
            </form>
          )}
          {confirming?.id === row.id && confirming.action === "anonymize-group" && (
            <form aria-label="Escopo da anonimização em grupos" className="grid gap-3 border-t border-border pt-3"
              onSubmit={(event) => submitGroupErase(event, row.id)}>
              <label className="grid max-w-xs gap-1 text-sm font-medium">Número do WhatsApp com código do país
                <Input inputMode="numeric" value={groupPhone} placeholder="Somente números" required disabled={busy}
                  pattern="[1-9][0-9]{7,14}" minLength={8} maxLength={15}
                  onChange={(event) => { setGroupPhone(event.target.value); setGroupScope(null); }} />
              </label>
              {groupScope && (groupScope.messages === 0
                ? <p role="status" className="text-sm text-slate-600">Nenhuma mensagem localizada para este número.</p>
                : <>
                    <dl aria-label="Dados incluídos" className="grid max-w-md grid-cols-2 gap-3 text-sm sm:grid-cols-4">
                      {(["groups", "messages", "tasks", "attachments"] as const).map((field, index) => (
                        <div key={field} className="min-w-0">
                          <dt className="text-xs text-slate-600">{["Grupos", "Mensagens", "Tarefas", "Anexos"][index]}</dt>
                          <dd className="font-semibold tabular-nums">{groupScope[field]}</dd>
                        </div>
                      ))}
                    </dl>
                    <label className="flex items-start gap-2 text-sm">
                      <input type="checkbox" className="mt-1" required disabled={busy} />
                      Confirmei que este número pertencia ao titular no período das mensagens e autorizo a anonimização.
                    </label>
                  </>)}
              <div className="flex flex-wrap gap-2">
                {!groupScope && <Button type="submit" size="sm" variant="outline" disabled={busy}>
                  {busy ? "Consultando…" : "Conferir escopo"}
                </Button>}
                {groupScope && groupScope.messages > 0 && <Button type="submit" size="sm" variant="danger" disabled={busy}>
                  Anonimizar mensagens
                </Button>}
                <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancelar</Button>
              </div>
            </form>
          )}
          {confirming?.id === row.id && confirming.action !== "export" && confirming.action !== "anonymize-group" &&
            <form key={confirming.action} className="grid gap-2 border-t border-border pt-3"
              onSubmit={(event) => {
                event.preventDefault();
                if (confirming.action !== "anonymize-group") execute(row.id, confirming.action);
              }}>
            <label className="flex items-start gap-2 text-sm">
              <input className="mt-1" type="checkbox" required />
              {confirming.action === "verify" && "Confirmei a identidade da pessoa titular por um meio autorizado."}
              {confirming.action === "reject" && "Confirmo o encerramento desta solicitação sem executar a ação."}
              {confirming.action === "anonymize" && "Confirmo a limpeza irreversível do cadastro, do atendimento e dos anexos individuais elegíveis."}
            </label>
            <div className="flex flex-wrap gap-2">
              <Button type="submit" size="sm" disabled={busy} variant={confirming.action === "anonymize" ? "danger" : "primary"}>
                {actions[confirming.action]}
              </Button>
              <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancelar</Button>
            </div>
          </form>}
        </article>)}
        <div className="flex gap-2">
          <Button size="sm" variant="outline" disabled={offset === 0 || loading || busy}
            onClick={() => setOffset(offset - pageSize)}>Anterior</Button>
          <Button size="sm" variant="outline" disabled={rows.length < pageSize || loading || busy}
            onClick={() => setOffset(offset + pageSize)}>Próxima</Button>
        </div>
      </section>

      <section className="grid gap-3 border-t border-border pt-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Histórico de privacidade</h3>
          <Button size="sm" variant="outline" aria-expanded={showAudit} onClick={() => {
            setAuditRequest(""); setAuditOffset(0); setShowAudit(!showAudit || !!auditRequest);
          }}>{showAudit && !auditRequest ? "Ocultar" : "Ver todo o histórico"}</Button>
        </div>
        {showAudit && <>
          {auditRequest && <p className="break-all text-xs text-slate-600">Solicitação {auditRequest}</p>}
          {auditLoading ? <p className="text-sm text-slate-600" role="status">Carregando histórico…</p> :
          audit.length ? <ul className="grid gap-2">
            {audit.map((row) => <li key={row.id} className="flex flex-wrap justify-between gap-2 border-b border-border pb-2 text-sm">
              <div className="grid gap-1">
                <span>{auditActions[row.action] ?? row.action}</span>
                {row.changes.consent && <span className="text-xs text-slate-600">Consentimento · {consents[row.changes.consent]}</span>}
                {row.changes.retentionHold !== undefined && <span className="text-xs text-slate-600">
                  {row.changes.retentionHold ? "Retenção ativada" : "Retenção removida"}
                </span>}
                {row.changes.messages !== undefined && <span className="text-xs text-slate-600">
                  Mensagens {row.changes.messages} · Grupos {row.changes.groups} · Tarefas {row.changes.tasks}
                </span>}
                {row.userId && <span className="break-all text-xs text-slate-600">Responsável {row.userId}</span>}
              </div>
              <time dateTime={row.createdAt} className="text-xs text-slate-600">{localDate(row.createdAt)}</time>
            </li>)}
          </ul> : <p className="text-sm text-slate-600">Nenhuma ação nesta página.</p>}
          <div className="flex gap-2">
            <Button size="sm" variant="outline" disabled={auditOffset === 0 || auditLoading}
              onClick={() => setAuditOffset(auditOffset - pageSize)}>Anterior</Button>
            <Button size="sm" variant="outline" disabled={audit.length < pageSize || auditLoading}
              onClick={() => setAuditOffset(auditOffset + pageSize)}>Próxima</Button>
          </div>
        </>}
      </section>
      <p className="text-xs leading-relaxed text-slate-600">
        Arquivos externos, backups, eventos brutos e dados em outros sistemas exigem revisão separada.
        Revise a exportação antes de compartilhá-la.
      </p>
    </section>
  );
}
