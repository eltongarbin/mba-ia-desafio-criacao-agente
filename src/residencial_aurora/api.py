"""FastAPI surface for persistent Residencial Aurora conversations."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, status
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from .agents import API_USER_ID, APP_NAME, build_agent
from .regulation import Regulation
from .storage import DEFAULT_DATABASE_PATH, DomainStore


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    apartamento: StrictStr


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    texto: StrictStr = Field(min_length=1, max_length=20_000)


class ConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: StrictStr = Field(min_length=1, max_length=100)
    confirmado: StrictBool


def _database_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def _serialize_event(event: Any) -> dict[str, Any]:
    if hasattr(event, "model_dump"):
        return event.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(event, dict):
        return event
    raise TypeError(f"Unsupported ADK event value: {type(event)!r}")


def _event_text(event: Any) -> str:
    content = getattr(event, "content", None)
    if not content:
        return ""
    parts = getattr(content, "parts", None) or []
    return "".join(part.text or "" for part in parts if getattr(part, "text", None))


def _is_final_response(event: Any) -> bool:
    predicate = getattr(event, "is_final_response", None)
    return bool(predicate()) if callable(predicate) else bool(getattr(event, "turn_complete", False))


def create_app(
    database_path: str | Path | None = None,
    *,
    runner: Any | None = None,
    session_service: Any | None = None,
    store: DomainStore | None = None,
    regulation: Regulation | None = None,
) -> FastAPI:
    configured_path = database_path or (
        store.database_path if store is not None else os.getenv("AURORA_DATABASE_PATH") or DEFAULT_DATABASE_PATH
    )
    db_path = Path(configured_path).expanduser().resolve()
    domain_store = store or DomainStore(db_path)
    regulation_source = regulation or Regulation()
    injected_runner = runner
    injected_session_service = session_service
    locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        domain_store.initialize()
        service = injected_session_service or DatabaseSessionService(db_url=_database_url(db_path))
        application.state.session_service = service
        application.state.runner = injected_runner or Runner(
            agent=build_agent(domain_store, regulation_source),
            app_name=APP_NAME,
            session_service=service,
        )
        try:
            yield
        finally:
            if injected_session_service is None:
                await service.close()

    application = FastAPI(
        title="Residencial Aurora API",
        version="1.0.0",
        description="Assistente de condomínio com isolamento e confirmações aplicados pelo servidor.",
        lifespan=lifespan,
    )
    application.state.store = domain_store
    application.state.regulation = regulation_source

    def get_session_service() -> Any:
        service = getattr(application.state, "session_service", None)
        if service is None:
            raise HTTPException(status_code=503, detail="Serviço de sessões ainda não inicializado")
        return service

    async def read_adk_session(session_id: str) -> Any:
        session = await get_session_service().get_session(
            app_name=APP_NAME,
            user_id=API_USER_ID,
            session_id=session_id,
        )
        if session is None:
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        return session

    async def sync_events(session_id: str) -> None:
        session = await read_adk_session(session_id)
        domain_store.sync_adk_events(
            session_id,
            [_serialize_event(event) for event in (session.events or [])],
        )

    async def run_message(session_id: str, text: str) -> dict[str, Any]:
        await read_adk_session(session_id)
        if not os.getenv("GOOGLE_API_KEY") and injected_runner is None:
            raise HTTPException(
                status_code=503,
                detail="Configure GOOGLE_API_KEY para habilitar o modelo Gemini.",
            )
        lock = locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            response = ""
            try:
                async for event in application.state.runner.run_async(
                    user_id=API_USER_ID,
                    session_id=session_id,
                    new_message=types.Content(
                        role="user",
                        parts=[types.Part(text=text)],
                    ),
                ):
                    event_text = _event_text(event)
                    if _is_final_response(event) and event_text:
                        response = event_text
            except HTTPException:
                raise
            except Exception as error:
                # Preserve any events the ADK service already wrote before returning an error.
                try:
                    await sync_events(session_id)
                except Exception:
                    pass
                raise HTTPException(
                    status_code=502,
                    detail="Não foi possível processar a mensagem com o agente.",
                ) from error
            await sync_events(session_id)
            return {
                "resposta": response,
                "confirmacoes_pendentes": domain_store.pending_confirmations(session_id),
            }

    @application.post("/sessoes", status_code=status.HTTP_201_CREATED)
    async def create_session(request: CreateSessionRequest) -> dict[str, str]:
        if not domain_store.has_apartment(request.apartamento):
            raise HTTPException(status_code=422, detail="Apartamento inexistente")
        session_id = str(uuid.uuid4())
        service = get_session_service()
        domain_store.bind_session(session_id, request.apartamento)
        try:
            await service.create_session(
                app_name=APP_NAME,
                user_id=API_USER_ID,
                session_id=session_id,
                state={"apartment": request.apartamento},
            )
        except Exception:
            domain_store.unbind_session(session_id)
            raise HTTPException(status_code=500, detail="Não foi possível criar a sessão")
        return {"session_id": session_id}

    @application.post("/sessoes/{session_id}/mensagens")
    async def send_message(session_id: str, request: MessageRequest) -> dict[str, Any]:
        if not domain_store.session_exists(session_id):
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        return await run_message(session_id, request.texto)

    @application.post("/sessoes/{session_id}/confirmacoes")
    async def resolve_confirmation(
        session_id: str, request: ConfirmationRequest
    ) -> dict[str, Any]:
        if not domain_store.session_exists(session_id):
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        lock = locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            result = domain_store.confirm(session_id, request.id, request.confirmado)
            if result is None:
                raise HTTPException(status_code=409, detail="Confirmação inexistente ou já resolvida")
            session = await read_adk_session(session_id)
            audit = {
                "tipo": "decisao_confirmacao",
                "id": request.id,
                "decisao": "aprovada" if request.confirmado else "negada",
                "resultado": result,
            }
            event = Event(
                author="residencial_aurora_server",
                invocation_id=f"confirmation-{uuid.uuid4()}",
                content=types.Content(
                    role="model",
                    parts=[types.Part(text=json.dumps(audit, ensure_ascii=False, sort_keys=True))],
                ),
                turn_complete=True,
            )
            await get_session_service().append_event(session, event)
            domain_store.sync_adk_events(
                session_id,
                [_serialize_event(item) for item in (session.events or [])],
            )
            if result["status"] == "denied":
                response = "A solicitação foi negada e não foi executada."
            elif result["status"] == "unavailable":
                response = "A área deixou de estar disponível antes da confirmação; nenhuma reserva foi criada."
            elif result.get("action") == "autorizar_visitante":
                response = f"A autorização de {result['nome']} para {result['data']} foi registrada."
            else:
                response = (
                    f"A reserva foi confirmada: {result['area']} em {result['data']} "
                    f"(código {result['codigo']})."
                )
            return {
                "resposta": response,
                "confirmacoes_pendentes": domain_store.pending_confirmations(session_id),
            }

    @application.get("/sessoes/{session_id}/eventos")
    async def session_events(session_id: str) -> list[dict[str, Any]]:
        if not domain_store.session_exists(session_id):
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        return domain_store.list_events(session_id)

    @application.get("/apartamentos/{numero}/reservas")
    async def apartment_reservations(numero: str) -> list[dict[str, Any]]:
        if not domain_store.has_apartment(numero):
            raise HTTPException(status_code=404, detail="Apartamento não encontrado")
        return domain_store.list_reservations(numero)

    @application.get("/apartamentos/{numero}/visitantes")
    async def apartment_visitors(numero: str) -> list[dict[str, Any]]:
        if not domain_store.has_apartment(numero):
            raise HTTPException(status_code=404, detail="Apartamento não encontrado")
        return domain_store.list_visitors(numero)

    return application


app = create_app()
