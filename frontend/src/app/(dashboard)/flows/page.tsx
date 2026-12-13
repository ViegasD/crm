"use client";
import { useEffect, useState } from "react";
import { useAuthStore } from "@/stores/auth-store";
import { flowsApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import type { Flow } from "@/types/flow";
import { Button } from "@/components/ui/button";
import { Modal } from "@/components/ui/modal";
import { Input, Label } from "@/components/ui/form";
import { Plus, Play, Pause, Pencil, Trash2 } from "lucide-react";
import { useRouter } from "next/navigation";

export default function FlowsPage() {
  const { currentWorkspace } = useAuthStore();
  const [flows, setFlows] = useState<Flow[]>([]);
  const [loading, setLoading] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [error, setError] = useState("");
  const router = useRouter();

  useEffect(() => {
    if (!currentWorkspace) return;
    setLoading(true);
    flowsApi.list(currentWorkspace.id)
      .then((r) => setFlows(r.data ?? []))
      .catch(() => setError("Não foi possível carregar os fluxos."))
      .finally(() => setLoading(false));
  }, [currentWorkspace?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  async function toggleActive(flow: Flow) {
    if (!currentWorkspace) return;
    setError("");
    try {
      const action = flow.active ? flowsApi.deactivate : flowsApi.activate;
      const { data } = await action(currentWorkspace.id, flow.id);
      setFlows((prev) => prev.map((f) => f.id === flow.id ? data : f));
    } catch (error) {
      setError(flowError(error, "Não foi possível alterar o estado do fluxo."));
    }
  }

  async function deleteFlow(id: string) {
    if (!currentWorkspace) return;
    if (!confirm("Excluir este fluxo?")) return;
    setError("");
    try {
      await flowsApi.delete(currentWorkspace.id, id);
      setFlows((prev) => prev.filter((f) => f.id !== id));
    } catch (error) {
      setError(flowError(error, "Não foi possível excluir o fluxo."));
    }
  }

  return (
    <div className="flex h-full flex-col">
      <div className="flex items-center justify-between border-b border-border bg-white px-6 py-3">
        <h1 className="text-base font-semibold text-slate-900">Fluxos</h1>
        <Button size="sm" onClick={() => setCreateOpen(true)}>
          <Plus className="h-3.5 w-3.5" /> Novo fluxo
        </Button>
      </div>

      <div className="flex-1 overflow-y-auto px-6 py-6">
        {error && <p className="mb-3 text-sm text-danger" role="alert">{error}</p>}
        {loading && <p className="text-sm text-muted">Carregando fluxos…</p>}
        <div className="flex flex-col gap-3 max-w-2xl">
          {flows.map((flow) => (
            <div key={flow.id} className="flex items-center justify-between rounded-lg border border-border bg-white p-4">
              <div>
                <div className="flex items-center gap-2">
                  <p className="font-medium text-slate-900">{flow.name}</p>
                  <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${flow.active ? "bg-green-100 text-green-800" : "bg-slate-100 text-slate-600"}`}>
                    {flow.active ? "Ativo" : "Rascunho"}
                  </span>
                </div>
                {flow.description && <p className="text-xs text-muted">{flow.description}</p>}
              </div>
              <div className="flex items-center gap-2">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => router.push(`/flows/${flow.id}`)}
                  title="Abrir fluxo"
                  aria-label="Abrir fluxo"
                >
                  <Pencil className="h-3.5 w-3.5" />
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => toggleActive(flow)}
                  title={flow.active ? "Desativar" : "Ativar"}
                  aria-label={flow.active ? "Desativar" : "Ativar"}
                >
                  {flow.active ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
                </Button>
                <Button variant="ghost" size="sm" onClick={() => deleteFlow(flow.id)} title="Excluir" aria-label="Excluir">
                  <Trash2 className="h-3.5 w-3.5 text-danger" />
                </Button>
              </div>
            </div>
          ))}
          {!loading && flows.length === 0 && (
            <div className="rounded-lg border border-dashed border-border p-12 text-center text-sm text-muted">
              Crie um fluxo para receber, orientar e encaminhar atendimentos.
            </div>
          )}
        </div>
      </div>

      <CreateFlowModal
        open={createOpen}
        workspaceId={currentWorkspace?.id ?? ""}
        onClose={() => setCreateOpen(false)}
        onCreated={(f) => {
          setFlows((prev) => [...prev, f]);
          router.push(`/flows/${f.id}`);
        }}
      />
    </div>
  );
}

function CreateFlowModal({ open, onClose, workspaceId, onCreated }: {
  open: boolean; onClose: () => void; workspaceId: string; onCreated: (f: Flow) => void;
}) {
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) { setError("Informe o nome do fluxo."); return; }
    setLoading(true);
    try {
      const r = await flowsApi.create(workspaceId, { name: name.trim(), description });
      onCreated(r.data as Flow);
      onClose();
      setName(""); setDescription(""); setError("");
    } catch (error) {
      setError(flowError(error, "Não foi possível criar o fluxo."));
    } finally {
      setLoading(false);
    }
  }

  return (
    <Modal open={open} onClose={onClose} title="Novo fluxo">
      <form onSubmit={handleSubmit} className="flex flex-col gap-4">
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="flow-name">Nome</Label>
          <Input id="flow-name" required maxLength={255} value={name} onChange={(e) => setName(e.target.value)} placeholder="Ex. Triagem de suporte" />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="flow-description">Descrição</Label>
          <Input id="flow-description" value={description} onChange={(e) => setDescription(e.target.value)} />
        </div>
        {error && <p className="text-sm text-danger">{error}</p>}
        <div className="flex gap-2 justify-end">
          <Button variant="outline" type="button" onClick={onClose}>Cancelar</Button>
          <Button type="submit" loading={loading}>Criar</Button>
        </div>
      </form>
    </Modal>
  );
}

