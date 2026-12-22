"""FastAPI surface for persistent Residencial Aurora conversations."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager, suppress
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


logger = logging.getLogger(__name__)
AUDIT_RETRY_INTERVAL_SECONDS = 5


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
    return f"sqlite+aiosqlite:///{path.as_posix()}?timeout=30"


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


def _error_response(description: str, *, validation: bool = False) -> dict[str, Any]:
    detail_schema: dict[str, Any]
    if validation:
        detail_schema = {
            "anyOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "object"}},
            ]
        }
    else:
        detail_schema = {"type": "string"}
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {"detail": detail_schema},
                    "required": ["detail"],
                    "additionalProperties": False,
                }
            }
        },
    }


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
    audit_retry_task: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        nonlocal audit_retry_task
        domain_store.initialize()
        service = injected_session_service or DatabaseSessionService(db_url=_database_url(db_path))
        application.state.session_service = service
        application.state.runner = injected_runner or Runner(
            agent=build_agent(domain_store, regulation_source),
            app_name=APP_NAME,
            session_service=service,
        )
        await retry_pending_confirmation_audits()
        audit_retry_task = asyncio.create_task(retry_confirmation_audits_periodically())
        try:
            yield
        finally:
            if audit_retry_task is not None:
                audit_retry_task.cancel()
                with suppress(asyncio.CancelledError):
                    await audit_retry_task
                audit_retry_task = None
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

    def session_lock(session_id: str) -> asyncio.Lock:
        return locks.setdefault(session_id, asyncio.Lock())

    async def sync_events(session_id: str) -> None:
        session = await read_adk_session(session_id)
        await asyncio.to_thread(
            domain_store.sync_adk_events,
            session_id,
            [_serialize_event(event) for event in (session.events or [])],
        )

    async def deliver_pending_confirmation_audits(session_id: str) -> None:
        entries = await asyncio.to_thread(
            domain_store.pending_confirmation_audits, session_id
        )
        for entry in entries:
            confirmation_id = entry["confirmation_id"]
            invocation_id = f"confirmation-{confirmation_id}"
            try:
                session = await read_adk_session(session_id)
                event_exists = any(
                    getattr(event, "invocation_id", None) == invocation_id
                    for event in (session.events or [])
                )
                if not event_exists:
                    audit_event = Event(
                        author="residencial_aurora_server",
                        invocation_id=invocation_id,
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part(
                                    text=json.dumps(
                                        entry["payload"],
                                        ensure_ascii=False,
                                        sort_keys=True,
                                    )
                                )
                            ],
                        ),
                        turn_complete=True,
                    )
                    try:
                        await get_session_service().append_event(session, audit_event)
                    except Exception:
                        # The append may have committed before its caller observed
                        # an error; reload and test the stable invocation identity.
                        logger.warning(
                            "ADK audit append raised for confirmation %s",
                            confirmation_id,
                            exc_info=True,
                        )
                    session = await read_adk_session(session_id)
                    event_exists = any(
                        getattr(event, "invocation_id", None) == invocation_id
                        for event in (session.events or [])
                    )
                if not event_exists:
                    continue
                await asyncio.to_thread(
                    domain_store.sync_adk_events,
                    session_id,
                    [_serialize_event(event) for event in (session.events or [])],
                )
                await asyncio.to_thread(
                    domain_store.mark_confirmation_audit_delivered, confirmation_id
                )
            except Exception:
                logger.warning(
                    "Could not deliver audit for confirmation %s; it remains pending",
                    confirmation_id,
                    exc_info=True,
                )

    async def retry_pending_confirmation_audits() -> None:
        entries = await asyncio.to_thread(domain_store.pending_confirmation_audits)
        session_ids = dict.fromkeys(entry["session_id"] for entry in entries)
        for session_id in session_ids:
            async with session_lock(session_id):
                await deliver_pending_confirmation_audits(session_id)

    async def retry_confirmation_audits_periodically() -> None:
        while True:
            await asyncio.sleep(AUDIT_RETRY_INTERVAL_SECONDS)
            try:
                await retry_pending_confirmation_audits()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Could not scan pending confirmation audits")

    async def run_message(session_id: str, text: str) -> dict[str, Any]:
        await read_adk_session(session_id)
        if not os.getenv("GOOGLE_API_KEY") and injected_runner is None:
            raise HTTPException(
                status_code=503,
                detail="Configure GOOGLE_API_KEY para habilitar o modelo Gemini.",
            )
        lock = session_lock(session_id)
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
            pending_confirmations = await asyncio.to_thread(
                domain_store.pending_confirmations, session_id
            )
            return {
                "resposta": response,
                "confirmacoes_pendentes": pending_confirmations,
            }

    @application.post(
        "/sessoes",
        status_code=status.HTTP_201_CREATED,
        responses={
            422: _error_response(
                "Corpo inválido ou apartamento inexistente; detail é uma lista de erros de validação ou uma mensagem de negócio.",
                validation=True,
            ),
            500: _error_response("Falha ao criar a sessão ADK; detail contém uma mensagem."),
            503: _error_response("Serviço de sessões ainda não inicializado; detail contém uma mensagem."),
        },
    )
    async def create_session(request: CreateSessionRequest) -> dict[str, str]:
        if not await asyncio.to_thread(domain_store.has_apartment, request.apartamento):
            raise HTTPException(status_code=422, detail="Apartamento inexistente")
        session_id = str(uuid.uuid4())
        service = get_session_service()
        await asyncio.to_thread(domain_store.bind_session, session_id, request.apartamento)
        try:
            await service.create_session(
                app_name=APP_NAME,
                user_id=API_USER_ID,
                session_id=session_id,
                state={"apartment": request.apartamento},
            )
        except Exception as error:
            await asyncio.to_thread(domain_store.unbind_session, session_id)
            raise HTTPException(status_code=500, detail="Não foi possível criar a sessão") from error
        return {"session_id": session_id}

    @application.post(
        "/sessoes/{session_id}/mensagens",
        responses={
            404: _error_response("Sessão inexistente; detail contém uma mensagem."),
            422: _error_response("Corpo inválido; detail contém uma lista de erros de validação.", validation=True),
            502: _error_response("Falha ao executar o agente; detail contém uma mensagem."),
            503: _error_response(
                "Serviço de sessões não inicializado ou GOOGLE_API_KEY ausente sem runner injetado; detail contém uma mensagem."
            ),
        },
    )
    async def send_message(session_id: str, request: MessageRequest) -> dict[str, Any]:
        if not await asyncio.to_thread(domain_store.session_exists, session_id):
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        return await run_message(session_id, request.texto)

    @application.post(
        "/sessoes/{session_id}/confirmacoes",
        responses={
            404: _error_response("Sessão inexistente; detail contém uma mensagem."),
            409: _error_response("Confirmação inexistente, de outra sessão ou já resolvida; detail contém uma mensagem."),
            422: _error_response("Corpo inválido; detail contém uma lista de erros de validação.", validation=True),
        },
    )
    async def resolve_confirmation(
        session_id: str, request: ConfirmationRequest
    ) -> dict[str, Any]:
        if not await asyncio.to_thread(domain_store.session_exists, session_id):
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        lock = session_lock(session_id)
        async with lock:
            result = await asyncio.to_thread(
                domain_store.confirm, session_id, request.id, request.confirmado
            )
            if result is None:
                raise HTTPException(status_code=409, detail="Confirmação inexistente ou já resolvida")
            await deliver_pending_confirmation_audits(session_id)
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
            pending_confirmations = await asyncio.to_thread(
                domain_store.pending_confirmations, session_id
            )
            audit_pending = await asyncio.to_thread(
                domain_store.confirmation_audit_pending, request.id
            )
            return {
                "resposta": response,
                "confirmacoes_pendentes": pending_confirmations,
                "auditoria_pendente": audit_pending,
            }

    @application.get(
        "/sessoes/{session_id}/eventos",
        responses={404: _error_response("Sessão inexistente; detail contém uma mensagem.")},
    )
    async def session_events(session_id: str) -> list[dict[str, Any]]:
        if not await asyncio.to_thread(domain_store.session_exists, session_id):
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        async with session_lock(session_id):
            await deliver_pending_confirmation_audits(session_id)
            return await asyncio.to_thread(domain_store.list_events, session_id)

    @application.get(
        "/apartamentos/{numero}/reservas",
        responses={404: _error_response("Apartamento inexistente; detail contém uma mensagem.")},
    )
    async def apartment_reservations(numero: str) -> list[dict[str, Any]]:
        if not await asyncio.to_thread(domain_store.has_apartment, numero):
            raise HTTPException(status_code=404, detail="Apartamento não encontrado")
        return await asyncio.to_thread(domain_store.list_reservations, numero)

    @application.get(
        "/apartamentos/{numero}/visitantes",
        responses={404: _error_response("Apartamento inexistente; detail contém uma mensagem.")},
    )
    async def apartment_visitors(numero: str) -> list[dict[str, Any]]:
        if not await asyncio.to_thread(domain_store.has_apartment, numero):
            raise HTTPException(status_code=404, detail="Apartamento não encontrado")
        return await asyncio.to_thread(domain_store.list_visitors, numero)

    return application


app = create_app()
