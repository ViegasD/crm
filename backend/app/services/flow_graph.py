"""Validation and deterministic evaluation shared by preview and live flows."""

from dataclasses import dataclass
from datetime import time
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.models.enums import FlowTriggerType
from app.schemas.flow import FlowGraphIn


class InvalidFlow(ValueError):
    pass


LIVE_TRIGGERS = {
    FlowTriggerType.message_received, FlowTriggerType.conversation_created, FlowTriggerType.keyword_match,
}
CONTEXT_CHECKS = {"service_operational", "appointment_scheduled", "invoice_paid"}
FOLLOWUP_REQUESTS = {
    "appointment": "Solicitação de agendamento",
    "documents": "Solicitação de documentos",
    "billing": "Solicitação de cobrança",
}


def outgoing_text(node):
    params = node.parameters
    if node.type == "message":
        return params["text"]
    if node.type == "menu":
        return params["prompt"] + "\n\n" + "\n".join(f"{i}. {opt}" for i, opt in enumerate(params["options"], 1))
    if node.type == "question":
        return params["prompt"]
    return ""


def _text(value, limit=4096):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def normalize(text):
    return " ".join((text or "").casefold().split())


def trigger_matches(trigger_type, parameters, message, first_message):
    if trigger_type == FlowTriggerType.conversation_created:
        return first_message
    if trigger_type == FlowTriggerType.keyword_match:
        keyword = normalize(parameters["keyword"])
        return re.search(r"(?<!\w)" + re.escape(keyword) + r"(?!\w)", normalize(message)) is not None
    return trigger_type == FlowTriggerType.message_received


@dataclass
class CompiledFlow:
    start: str
    nodes: dict
    edges: dict


def _required_branches(node):
    kind, params = node.type, node.parameters
    if kind == "request_followup":
        if not isinstance(params.get("request"), str) or params["request"] not in FOLLOWUP_REQUESTS:
            raise InvalidFlow("Selecione o tipo de solicitação que será encaminhada à equipe.")
        if params["request"] == "documents" and "document_title" in params and params["document_title"] != "" and not _text(params["document_title"], 120):
            raise InvalidFlow("Informe o nome do documento solicitado com até 120 caracteres.")
        if (params["request"] == "appointment" and "booking_service" in params
                and params["booking_service"] != "" and not _text(params["booking_service"], 120)):
            raise InvalidFlow("Informe o nome do serviço de agendamento com até 120 caracteres.")
        return set()
    if kind in {"assign_agent", "end"}:
        if kind == "assign_agent" and "reason" in params and not _text(params["reason"], 200):
            raise InvalidFlow("Informe um motivo de transferência com até 200 caracteres.")
        return set()
    if kind in {"message", "menu", "question"}:
        field = "text" if kind == "message" else "prompt"
        if not _text(params.get(field), 3500):
            raise InvalidFlow("Preencha a mensagem ou pergunta com até 3.500 caracteres.")
    if kind == "menu":
        options = params.get("options")
        if not isinstance(options, list) or not 2 <= len(options) <= 5 or not all(_text(o, 60) for o in options):
            raise InvalidFlow("O menu precisa de duas a cinco opções com até 60 caracteres cada.")
        if len({normalize(option) for option in options}) != len(options):
            raise InvalidFlow("As opções de um menu precisam ser diferentes.")
        return {"fallback", *(str(i + 1) for i in range(len(options)))}
    if kind == "question":
        variable = params.get("variable")
        if not isinstance(variable, str) or not re.fullmatch(r"[a-z][a-zA-Z0-9]{0,39}", variable):
            raise InvalidFlow("Nomeie a resposta com letras e números, começando por letra minúscula.")
    if kind == "condition":
        if not _text(params.get("text"), 200) or params.get("operator") not in ("contains", "equals"):
            raise InvalidFlow("Configure o texto e a comparação para a condição.")
        return {"yes", "no"}
    if kind == "context_check":
        if not isinstance(params.get("field"), str) or params["field"] not in CONTEXT_CHECKS:
            raise InvalidFlow("Selecione o dado de atendimento que o fluxo pode consultar.")
        return {"yes", "no", "unknown"}
    if kind == "business_hours":
        try:
            ZoneInfo(params["timezone"])
            start, end = (time.fromisoformat(params[k]) for k in ("start", "end"))
            days = params["days"]
            if start.tzinfo or end.tzinfo or start >= end or not isinstance(days, list) or not days:
                raise ValueError
            if any(type(day) is not int or not 0 <= day <= 6 for day in days):
                raise ValueError
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            raise InvalidFlow("Configure fuso IANA, dias da semana e um intervalo no mesmo dia.") from None
        return {"yes", "no"}
    if kind in {"trigger", "message", "question"}:
        return {"default"}
    raise InvalidFlow(f"Etapa indisponível para execução ({kind}).")


def compile_graph(graph: FlowGraphIn, trigger_type: FlowTriggerType) -> CompiledFlow:
    if graph.version != 1:
        raise InvalidFlow("A versão deste grafo não é suportada.")
    if trigger_type not in LIVE_TRIGGERS:
        raise InvalidFlow("Use primeira mensagem, mensagem recebida ou palavra-chave.")
    nodes = {node.id: node for node in graph.nodes}
    triggers = [node for node in graph.nodes if node.type == "trigger"]
    if len(nodes) != len(graph.nodes) or any(not _text(node_id, 255) for node_id in nodes):
        raise InvalidFlow("Cada etapa precisa de um identificador distinto.")
    if len(triggers) != 1:
        raise InvalidFlow("O fluxo precisa de uma única etapa de início.")
    start = triggers[0]
    if trigger_type == FlowTriggerType.keyword_match and not _text(start.parameters.get("keyword"), 100):
        raise InvalidFlow("Informe a palavra ou expressão que inicia o fluxo.")
    edges = {node_id: {} for node_id in nodes}
    edge_ids = set()
    for edge in graph.edges:
        branch = edge.source_handle or "default"
        if (edge.id in edge_ids or edge.source not in nodes or edge.target not in nodes
                or edge.target == start.id or branch in edges[edge.source]):
            raise InvalidFlow("Revise as ligações duplicadas ou que apontam para uma etapa inválida.")
        edges[edge.source][branch] = edge.target
        edge_ids.add(edge.id)
    for node in graph.nodes:
        expected = _required_branches(node)
        if edges[node.id].keys() != expected:
            label = node.label or node.id
            raise InvalidFlow(f"Conecte as saídas de {label} ({', '.join(sorted(expected)) or 'nenhuma saída'}).")
    segment_lengths, visiting = {}, set()

    def visit(node_id):
        if node_id in visiting:
            raise InvalidFlow("O fluxo contém uma ligação que retorna a uma etapa anterior.")
        if node_id not in segment_lengths:
            visiting.add(node_id)
            next_length = max((visit(target) for target in edges[node_id].values()), default=0)
            node = nodes[node_id]
            text_length = len(outgoing_text(node))
            if node.type in {"menu", "question"}:
                next_length = 0
            segment_length = text_length + next_length + (2 if text_length and next_length else 0)
            if segment_length > 4096:
                raise InvalidFlow("Reduza as mensagens consecutivas a até 4.096 caracteres por resposta.")
            visiting.remove(node_id)
            segment_lengths[node_id] = segment_length
        return segment_lengths[node_id]

    visit(start.id)
    if segment_lengths.keys() != nodes.keys():
        raise InvalidFlow("Conecte todas as etapas ao início do fluxo.")
    return CompiledFlow(start.id, nodes, edges)


def evaluate(graph, *, message, at, current=None, resuming=False, observations=None):
    """Return one uninterrupted segment. A menu or question waits for a new message."""
    steps = []
    node_id = current or graph.start
    answer = normalize(message)
    captured = {}
    observations = observations or {}
    while True:
        node = graph.nodes[node_id]
        kind, params = node.type, node.parameters
        branch = "default"
        step = {"id": node_id, "type": kind}
        if kind in {"end", "assign_agent", "request_followup"}:
            if kind == "assign_agent":
                step["reason"] = params.get("reason", "Encaminhamento pelo fluxo")
            elif kind == "request_followup":
                step["request"] = params["request"]
                step["reason"] = FOLLOWUP_REQUESTS[params["request"]]
                if params["request"] == "documents" and (title := params.get("document_title", "").strip()):
                    step["document_title"] = title
                if params["request"] == "appointment" and (title := params.get("booking_service", "").strip()):
                    step["booking_service"] = title
            return {"status": "completed", "steps": [*steps, step], "captured": captured}
        if kind in {"menu", "question"}:
            if not resuming:
                step["text"] = outgoing_text(node)
                return {"status": "waiting_input", "steps": [*steps, step], "captured": captured}
            resuming = False
            if kind == "menu":
                labels = {normalize(option): str(i) for i, option in enumerate(params["options"], 1)}
                numbers = set(labels.values())
                branch = answer if answer in numbers else labels.get(answer, "fallback")
            else:
                captured[params["variable"]] = (message or "")[:4096]
        elif kind == "message":
            step["text"] = params["text"]
        elif kind == "condition":
            expected = normalize(params["text"])
            matched = answer == expected if params["operator"] == "equals" else expected in answer
            branch = "yes" if matched else "no"
        elif kind == "context_check":
            value = observations.get(params["field"])
            branch = "unknown" if value is None else "yes" if value else "no"
            step["consulted_field"] = params["field"]
        elif kind == "business_hours":
            local = at.astimezone(ZoneInfo(params["timezone"]))
            opens, closes = (time.fromisoformat(params[key]) for key in ("start", "end"))
            branch = "yes" if local.weekday() in params["days"] and opens <= local.time() < closes else "no"
        steps.append({**step, "branch": branch})
        node_id = graph.edges[node_id][branch]
