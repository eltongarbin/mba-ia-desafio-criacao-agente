"""ADK tools whose authorization context is the server-owned session binding."""

from __future__ import annotations

from datetime import date
from typing import Any

from google.adk.tools import ToolContext

from .regulation import Regulation
from .storage import DomainStore


def make_tools(store: DomainStore, regulation: Regulation) -> dict[str, Any]:
    def trusted_session_id(tool_context: ToolContext) -> str:
        invocation = tool_context.get_invocation_context()
        return str(invocation.session.id)

    def reserve_area(area: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
        """Reserve a condominium common area by its name and ISO date."""
        try:
            result = store.stage_reservation(trusted_session_id(tool_context), area, data)
        except ValueError:
            return {"status": "invalid_date", "message": "Informe uma data no formato AAAA-MM-DD."}
        if result["status"] == "pending_confirmation":
            return {
                "status": "pending_confirmation",
                "confirmation_id": result["confirmation_id"],
                "action": result["action"],
                "details": result["details"],
                "message": "A reserva paga aguarda confirmação explícita pela API.",
            }
        if result["status"] == "confirmed":
            return {
                "status": "confirmed",
                "reservation": result["codigo"],
                "area": result["area"],
                "data": result["data"],
            }
        if result["status"] == "unavailable":
            return {
                "status": "unavailable",
                "area": result["area"],
                "data": result["data"],
                "message": "A área não está disponível nessa data.",
            }
        if result["status"] == "invalid_area":
            return {"status": "invalid_area", "message": "A área informada não foi encontrada."}
        return {"status": "error", "message": "Não foi possível concluir a solicitação."}

    def cancel_reservation(area: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
        """Cancel an active reservation belonging to the apartment bound to this session."""
        try:
            result = store.cancel_reservation(trusted_session_id(tool_context), area, data)
        except ValueError:
            return {"status": "invalid_date", "message": "Informe uma data no formato AAAA-MM-DD."}
        if result["status"] == "cancelled":
            return {"status": "cancelled", "area": result["area"], "data": result["data"]}
        return {"status": "not_found", "message": "Não encontrei uma reserva sua nessa área e data."}

    def list_my_reservations(tool_context: ToolContext) -> dict[str, Any]:
        """List active reservations for the apartment bound to this session."""
        apartment = store.session_apartment(trusted_session_id(tool_context))
        if apartment is None:
            return {"status": "error", "message": "Sessão inválida."}
        return {"reservas": store.list_reservations(apartment)}

    def authorize_visitor(nome: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
        """Stage visitor authorization; the server requires approval before storing it."""
        try:
            result = store.stage_visitor(trusted_session_id(tool_context), nome, data)
        except ValueError:
            return {"status": "invalid_date", "message": "Informe uma data no formato AAAA-MM-DD."}
        if result["status"] == "pending_confirmation":
            return {
                "status": "pending_confirmation",
                "confirmation_id": result["confirmation_id"],
                "action": result["action"],
                "details": result["details"],
                "message": "A autorização de visitante aguarda confirmação explícita pela API.",
            }
        return {"status": "error", "message": "Não foi possível registrar a solicitação."}

    def list_my_visitors(tool_context: ToolContext) -> dict[str, Any]:
        """List visitor authorizations for the apartment bound to this session."""
        apartment = store.session_apartment(trusted_session_id(tool_context))
        if apartment is None:
            return {"status": "error", "message": "Sessão inválida."}
        return {"visitantes": store.list_visitors(apartment)}

    def consult_regulation(pergunta: str) -> dict[str, Any]:
        """Search only the regulation articles relevant to a specific question."""
        return regulation.search(pergunta)

    return {
        "reserve_area": reserve_area,
        "cancel_reservation": cancel_reservation,
        "list_my_reservations": list_my_reservations,
        "authorize_visitor": authorize_visitor,
        "list_my_visitors": list_my_visitors,
        "consult_regulation": consult_regulation,
    }
