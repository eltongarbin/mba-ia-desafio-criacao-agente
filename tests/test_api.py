from __future__ import annotations

import asyncio
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi.testclient import TestClient
from google.adk.events import Event
from google.genai import types

from residencial_aurora.agents import APP_NAME
from residencial_aurora.api import create_app
from residencial_aurora.storage import DomainStore


class DeterministicRunner:
    """Small ADK-runner stand-in that still writes real persistent ADK events."""

    def __init__(self, store: DomainStore) -> None:
        self.store = store
        self.session_service: Any = None

    async def run_async(self, *, user_id: str, session_id: str, new_message: Any, **_: Any):
        text = new_message.parts[0].text
        operation, area, target_date = text.split("|")
        if operation == "paid":
            result = self.store.stage_reservation(session_id, area, target_date)
            response = "Aguardando confirmação." if result["status"] == "pending_confirmation" else "Área indisponível."
        elif operation == "free":
            result = self.store.stage_reservation(session_id, area, target_date)
            response = "Reserva registrada." if result["status"] == "confirmed" else "Área indisponível."
        elif operation == "visitor":
            result = self.store.stage_visitor(session_id, area, target_date)
            response = "Aguardando confirmação." if result["status"] == "pending_confirmation" else "Não foi possível registrar."
        elif operation == "cancel":
            result = self.store.cancel_reservation(session_id, area, target_date)
            response = "Reserva cancelada." if result["status"] == "cancelled" else "Não encontrei uma reserva ativa."
        else:
            raise AssertionError(f"Unexpected test operation: {operation}")

        event = Event(
            author="residencial_aurora_agent",
            invocation_id=f"test-{session_id}-{operation}-{target_date}",
            content=types.Content(role="model", parts=[types.Part(text=response)]),
            turn_complete=True,
        )
        session = await self.session_service.get_session(
            app_name=APP_NAME,
            user_id=user_id,
            session_id=session_id,
        )
        await self.session_service.append_event(session, event)
        yield event


class ConcurrencyRunner:
    """Runner with controllable latency for checking API lock scope."""

    def __init__(self) -> None:
        self.session_service: Any = None
        self._state_lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    async def run_async(self, *, user_id: str, session_id: str, new_message: Any, **_: Any):
        with self._state_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.1)
            response = f"Echo: {new_message.parts[0].text}"
            event = Event(
                author="concurrency_test_runner",
                invocation_id=f"concurrency-{uuid.uuid4()}",
                content=types.Content(role="model", parts=[types.Part(text=response)]),
                turn_complete=True,
            )
            session = await self.session_service.get_session(
                app_name=APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
            await self.session_service.append_event(session, event)
            yield event
        finally:
            with self._state_lock:
                self.active -= 1


def create_client(database_path, runner):
    app = create_app(database_path, runner=runner)
    return TestClient(app)


def new_session(client: TestClient, apartment: str) -> str:
    response = client.post("/sessoes", json={"apartamento": apartment})
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def stage_paid(client: TestClient, session_id: str, area="salao-de-festas", day="2030-04-20") -> str:
    response = client.post(
        f"/sessoes/{session_id}/mensagens",
        json={"texto": f"paid|{area}|{day}"},
    )
    assert response.status_code == 200, response.text
    pending = response.json()["confirmacoes_pendentes"]
    assert len(pending) == 1
    return pending[0]["id"]


def test_confirmation_is_session_scoped_and_approved_once(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        owner_session = new_session(client, "101")
        other_session = new_session(client, "302")
        confirmation_id = stage_paid(client, owner_session)

        foreign = client.post(
            f"/sessoes/{other_session}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert foreign.status_code == 409
        assert client.get("/apartamentos/101/reservas").json() == [
            {"codigo": "RSV-1377", "area": "quadra", "data": "2030-03-09"}
        ]

        approved = client.post(
            f"/sessoes/{owner_session}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert approved.status_code == 200, approved.text
        reservations = client.get("/apartamentos/101/reservas").json()
        assert len([row for row in reservations if row["area"] == "salao-de-festas"] ) == 1

        replay = client.post(
            f"/sessoes/{owner_session}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert replay.status_code == 409
        events = client.get(f"/sessoes/{owner_session}/eventos").json()
        assert len(events) >= 2
        assert '"tipo": "decisao_confirmacao"' in str(events[-1])


def test_denial_and_free_reservation_bypass_confirmation(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_id = new_session(client, "101")
        confirmation_id = stage_paid(client, session_id)
        denied = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": False},
        )
        assert denied.status_code == 200
        assert len(client.get("/apartamentos/101/reservas").json()) == 1
        assert denied.json()["confirmacoes_pendentes"] == []

        free = client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": "free|quadra|2030-04-06"},
        )
        assert free.status_code == 200
        assert free.json()["confirmacoes_pendentes"] == []
        assert any(
            row["area"] == "quadra" and row["data"] == "2030-04-06"
            for row in client.get("/apartamentos/101/reservas").json()
        )


def test_pending_confirmation_and_events_survive_api_restart(tmp_path):
    database_path = tmp_path / "aurora.sqlite3"
    first_store = DomainStore(database_path)
    first_runner = DeterministicRunner(first_store)
    with create_client(database_path, first_runner) as first_client:
        first_runner.session_service = first_client.app.state.session_service
        session_id = new_session(first_client, "101")
        confirmation_id = stage_paid(first_client, session_id)
        before_restart = first_client.get(f"/sessoes/{session_id}/eventos").json()
        assert len(before_restart) >= 1

    second_store = DomainStore(database_path)
    second_runner = DeterministicRunner(second_store)
    with create_client(database_path, second_runner) as second_client:
        second_runner.session_service = second_client.app.state.session_service
        persisted_events = second_client.get(f"/sessoes/{session_id}/eventos")
        assert persisted_events.status_code == 200
        assert persisted_events.json() == before_restart

        approval = second_client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert approval.status_code == 200, approval.text
        assert len(second_client.get(f"/sessoes/{session_id}/eventos").json()) > len(before_restart)


def test_competing_approvals_report_one_confirmation_and_one_unavailable(tmp_path):
    database_path = tmp_path / "aurora.sqlite3"
    store = DomainStore(database_path)
    runner = DeterministicRunner(store)
    with create_client(database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_one = new_session(client, "101")
        session_two = new_session(client, "201")
        day = "2030-05-11"
        id_one = stage_paid(client, session_one, day=day)
        id_two = stage_paid(client, session_two, day=day)

        def approve(session_id: str, confirmation_id: str):
            return client.post(
                f"/sessoes/{session_id}/confirmacoes",
                json={"id": confirmation_id, "confirmado": True},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(
                executor.map(
                    lambda args: approve(*args),
                    [(session_one, id_one), (session_two, id_two)],
                )
            )

        assert [response.status_code for response in responses] == [200, 200]
        outcomes = [response.json()["resposta"] for response in responses]
        assert sum(outcome.startswith("A reserva foi confirmada:") for outcome in outcomes) == 1
        assert sum("deixou de estar disponível" in outcome for outcome in outcomes) == 1
        active = [
            row
            for apartment in ("101", "201")
            for row in client.get(f"/apartamentos/{apartment}/reservas").json()
            if row["area"] == "salao-de-festas" and row["data"] == day
        ]
        assert len(active) == 1


def test_competing_free_reservations_report_one_success_and_one_unavailable(tmp_path):
    database_path = tmp_path / "aurora.sqlite3"
    store = DomainStore(database_path)
    runner = DeterministicRunner(store)
    with create_client(database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_one = new_session(client, "101")
        session_two = new_session(client, "201")
        day = "2098-05-11"

        def reserve(session_id: str):
            return client.post(
                f"/sessoes/{session_id}/mensagens",
                json={"texto": f"free|quadra|{day}"},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(reserve, [session_one, session_two]))

        assert [response.status_code for response in responses] == [200, 200]
        assert all(response.json()["confirmacoes_pendentes"] == [] for response in responses)
        outcomes = [response.json()["resposta"] for response in responses]
        assert outcomes.count("Reserva registrada.") == 1
        assert outcomes.count("Área indisponível.") == 1

        active = [
            row
            for apartment in ("101", "201")
            for row in client.get(f"/apartamentos/{apartment}/reservas").json()
            if row["area"] == "quadra" and row["data"] == day
        ]
        assert len(active) == 1


def test_visitor_authorization_requires_confirmation_and_cannot_be_replayed(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_id = new_session(client, "101")

        request = client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": "visitor|Joana Ribeiro|2030-04-21"},
        )
        assert request.status_code == 200, request.text
        pending = request.json()["confirmacoes_pendentes"]
        assert len(pending) == 1
        assert pending[0]["detalhes"] == {"nome": "Joana Ribeiro", "data": "2030-04-21"}
        assert not any(
            row["nome"] == "Joana Ribeiro"
            for row in client.get("/apartamentos/101/visitantes").json()
        )

        confirmation_id = pending[0]["id"]
        denied = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": False},
        )
        assert denied.status_code == 200
        assert not any(
            row["nome"] == "Joana Ribeiro"
            for row in client.get("/apartamentos/101/visitantes").json()
        )
        assert client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        ).status_code == 409

        approved_request = client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": "visitor|Joana Ribeiro|2030-04-21"},
        )
        approval_id = approved_request.json()["confirmacoes_pendentes"][0]["id"]
        approved = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": approval_id, "confirmado": True},
        )
        assert approved.status_code == 200, approved.text
        assert {
            "nome": "Joana Ribeiro",
            "data": "2030-04-21",
        } in client.get("/apartamentos/101/visitantes").json()
        assert client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": approval_id, "confirmado": True},
        ).status_code == 409


def test_visitor_authorization_survives_api_restart(tmp_path):
    database_path = tmp_path / "aurora.sqlite3"
    visitor = {"nome": "Marina Persistente", "data": "2030-04-22"}
    first_store = DomainStore(database_path)
    first_runner = DeterministicRunner(first_store)
    with create_client(database_path, first_runner) as first_client:
        first_runner.session_service = first_client.app.state.session_service
        session_id = new_session(first_client, "101")
        request = first_client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"visitor|{visitor['nome']}|{visitor['data']}"},
        )
        assert request.status_code == 200, request.text
        pending = request.json()["confirmacoes_pendentes"]
        assert len(pending) == 1

        approval = first_client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": pending[0]["id"], "confirmado": True},
        )
        assert approval.status_code == 200, approval.text
        assert visitor in first_client.get("/apartamentos/101/visitantes").json()

    second_store = DomainStore(database_path)
    second_runner = DeterministicRunner(second_store)
    with create_client(database_path, second_runner) as second_client:
        second_runner.session_service = second_client.app.state.session_service
        persisted = second_client.get("/apartamentos/101/visitantes")
        assert persisted.status_code == 200, persisted.text
        assert visitor in persisted.json()


def test_cancelled_reservation_stays_inactive_after_api_restart(tmp_path):
    database_path = tmp_path / "aurora.sqlite3"
    area = "quadra"
    day = "2098-05-12"
    first_store = DomainStore(database_path)
    first_runner = DeterministicRunner(first_store)
    with create_client(database_path, first_runner) as first_client:
        first_runner.session_service = first_client.app.state.session_service
        session_id = new_session(first_client, "101")
        reservation = first_client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"free|{area}|{day}"},
        )
        assert reservation.status_code == 200, reservation.text
        assert reservation.json()["resposta"] == "Reserva registrada."
        assert reservation.json()["confirmacoes_pendentes"] == []
        assert any(
            row["area"] == area and row["data"] == day
            for row in first_client.get("/apartamentos/101/reservas").json()
        )

        cancellation = first_client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"cancel|{area}|{day}"},
        )
        assert cancellation.status_code == 200, cancellation.text
        assert cancellation.json()["resposta"] == "Reserva cancelada."
        assert not any(
            row["area"] == area and row["data"] == day
            for row in first_client.get("/apartamentos/101/reservas").json()
        )

    second_store = DomainStore(database_path)
    second_runner = DeterministicRunner(second_store)
    with create_client(database_path, second_runner) as second_client:
        second_runner.session_service = second_client.app.state.session_service
        persisted = second_client.get("/apartamentos/101/reservas")
        assert persisted.status_code == 200, persisted.text
        assert not any(
            row["area"] == area and row["data"] == day for row in persisted.json()
        )

        available_again = second_client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"free|{area}|{day}"},
        )
        assert available_again.status_code == 200, available_again.text
        assert available_again.json()["resposta"] == "Reserva registrada."
        assert any(
            row["area"] == area and row["data"] == day
            for row in second_client.get("/apartamentos/101/reservas").json()
        )


def confirmation_audit_payloads(client: TestClient, session_id: str) -> list[dict[str, Any]]:
    events = client.get(f"/sessoes/{session_id}/eventos").json()
    payloads = []
    for event in events:
        content = event.get("content") or {}
        for part in content.get("parts") or []:
            text = part.get("text")
            if text:
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if payload.get("tipo") == "decisao_confirmacao":
                    payloads.append(payload)
    return payloads


def test_audit_append_failure_before_persistence_is_retried_by_events_route(
    tmp_path, monkeypatch
):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_id = new_session(client, "101")
        confirmation_id = stage_paid(client, session_id)
        service = client.app.state.session_service
        append_event = service.append_event
        failed_once = False

        async def fail_before_persist(session, event):
            nonlocal failed_once
            if event.author == "residencial_aurora_server" and not failed_once:
                failed_once = True
                raise RuntimeError("injected append failure")
            return await append_event(session, event)

        monkeypatch.setattr(service, "append_event", fail_before_persist)
        approved = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["auditoria_pendente"] is True
        assert store.confirmation_audit_pending(confirmation_id)

        payloads = confirmation_audit_payloads(client, session_id)
        assert [payload["id"] for payload in payloads] == [confirmation_id]
        assert not store.confirmation_audit_pending(confirmation_id)


def test_audit_append_failure_after_persistence_does_not_duplicate_event(
    tmp_path, monkeypatch
):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_id = new_session(client, "101")
        confirmation_id = stage_paid(client, session_id)
        service = client.app.state.session_service
        append_event = service.append_event
        failed_once = False

        async def persist_then_fail(session, event):
            nonlocal failed_once
            result = await append_event(session, event)
            if event.author == "residencial_aurora_server" and not failed_once:
                failed_once = True
                raise RuntimeError("injected post-persist failure")
            return result

        monkeypatch.setattr(service, "append_event", persist_then_fail)
        approved = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["auditoria_pendente"] is False
        assert not store.confirmation_audit_pending(confirmation_id)
        assert [payload["id"] for payload in confirmation_audit_payloads(client, session_id)] == [
            confirmation_id
        ]


def test_pending_confirmation_audit_is_delivered_after_api_restart(tmp_path, monkeypatch):
    database_path = tmp_path / "aurora.sqlite3"
    first_store = DomainStore(database_path)
    first_runner = DeterministicRunner(first_store)
    with create_client(database_path, first_runner) as first_client:
        first_runner.session_service = first_client.app.state.session_service
        session_id = new_session(first_client, "101")
        confirmation_id = stage_paid(first_client, session_id)
        service = first_client.app.state.session_service
        append_event = service.append_event

        async def fail_before_persist(session, event):
            if event.author == "residencial_aurora_server":
                raise RuntimeError("injected append failure")
            return await append_event(session, event)

        monkeypatch.setattr(service, "append_event", fail_before_persist)
        approved = first_client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": confirmation_id, "confirmado": True},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["auditoria_pendente"] is True

    second_store = DomainStore(database_path)
    second_runner = DeterministicRunner(second_store)
    with create_client(database_path, second_runner) as second_client:
        second_runner.session_service = second_client.app.state.session_service
        payloads = confirmation_audit_payloads(second_client, session_id)
        assert [payload["id"] for payload in payloads] == [confirmation_id]
        assert not second_store.confirmation_audit_pending(confirmation_id)
        assert any(
            row["area"] == "salao-de-festas" and row["data"] == "2030-04-20"
            for row in second_client.get("/apartamentos/101/reservas").json()
        )


def test_messages_overlap_across_sessions_but_serialize_within_one_session(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = ConcurrencyRunner()
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_one = new_session(client, "101")
        session_two = new_session(client, "201")

        def send(session_id: str, text: str):
            return client.post(
                f"/sessoes/{session_id}/mensagens",
                json={"texto": text},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            different_session_responses = list(
                executor.map(
                    lambda args: send(*args),
                    [(session_one, "one"), (session_two, "two")],
                )
            )
        assert [response.status_code for response in different_session_responses] == [200, 200]
        assert runner.max_active == 2

        runner.max_active = 0
        with ThreadPoolExecutor(max_workers=2) as executor:
            same_session_responses = list(
                executor.map(
                    lambda text: send(session_one, text),
                    ["first", "second"],
                )
            )
        assert [response.status_code for response in same_session_responses] == [200, 200]
        assert runner.max_active == 1


def _assert_validation_error(response) -> None:
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    assert {"loc", "msg", "type"} <= detail[0].keys()


def _assert_http_error(response, expected_status: int) -> None:
    assert response.status_code == expected_status, response.text
    body = response.json()
    assert set(body) == {"detail"}
    assert isinstance(body["detail"], str) and body["detail"]


def test_request_models_reject_invalid_shapes_and_enforce_string_boundaries(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = ConcurrencyRunner()
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        invalid_requests = [
            ("/sessoes", {}),
            ("/sessoes", {"apartamento": 101}),
            ("/sessoes", {"apartamento": "101", "extra": True}),
            ("/sessoes/missing-session/mensagens", {}),
            ("/sessoes/missing-session/mensagens", {"texto": ""}),
            ("/sessoes/missing-session/mensagens", {"texto": "x" * 20_001}),
            ("/sessoes/missing-session/mensagens", {"texto": 123}),
            ("/sessoes/missing-session/mensagens", {"texto": "x", "extra": True}),
            ("/sessoes/missing-session/confirmacoes", {}),
            (
                "/sessoes/missing-session/confirmacoes",
                {"id": "", "confirmado": True},
            ),
            (
                "/sessoes/missing-session/confirmacoes",
                {"id": "x" * 101, "confirmado": True},
            ),
            (
                "/sessoes/missing-session/confirmacoes",
                {"id": 1, "confirmado": True},
            ),
            (
                "/sessoes/missing-session/confirmacoes",
                {"id": "x", "confirmado": "true"},
            ),
            (
                "/sessoes/missing-session/confirmacoes",
                {"id": "x", "confirmado": True, "extra": 1},
            ),
        ]
        for path, body in invalid_requests:
            _assert_validation_error(client.post(path, json=body))

        # The inclusive string boundaries pass request validation and proceed to
        # the handler, which reports the deliberately unknown session as 404.
        for text in ("x", "x" * 20_000):
            _assert_http_error(
                client.post(
                    "/sessoes/missing-session/mensagens",
                    json={"texto": text},
                ),
                404,
            )
        for confirmation_id in ("x", "x" * 100):
            _assert_http_error(
                client.post(
                    "/sessoes/missing-session/confirmacoes",
                    json={"id": confirmation_id, "confirmado": False},
                ),
                404,
            )


def test_success_responses_match_documented_api_shapes(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    free_date = "2098-05-13"
    paid_date = "2098-05-14"
    visitor = {"nome": "Joana Contrato", "data": "2098-05-15"}

    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        created = client.post("/sessoes", json={"apartamento": "101"})
        assert created.status_code == 201, created.text
        assert set(created.json()) == {"session_id"}
        session_id = created.json()["session_id"]
        assert str(uuid.UUID(session_id)) == session_id

        free = client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"free|quadra|{free_date}"},
        )
        assert free.status_code == 200, free.text
        assert set(free.json()) == {"resposta", "confirmacoes_pendentes"}
        assert isinstance(free.json()["resposta"], str)
        assert free.json()["confirmacoes_pendentes"] == []
        reservations = client.get("/apartamentos/101/reservas")
        assert reservations.status_code == 200, reservations.text
        assert {"codigo", "area", "data"} <= next(
            row for row in reservations.json() if row["data"] == free_date
        ).keys()
        assert {
            "codigo": next(
                row["codigo"] for row in reservations.json() if row["data"] == free_date
            ),
            "area": "quadra",
            "data": free_date,
        } in reservations.json()

        staged = client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"paid|salao-de-festas|{paid_date}"},
        )
        assert staged.status_code == 200, staged.text
        pending = staged.json()["confirmacoes_pendentes"]
        assert len(pending) == 1
        assert set(pending[0]) == {"id", "acao", "detalhes"}
        assert isinstance(pending[0]["detalhes"], dict)
        approved = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": pending[0]["id"], "confirmado": True},
        )
        assert approved.status_code == 200, approved.text
        assert set(approved.json()) == {
            "resposta",
            "confirmacoes_pendentes",
            "auditoria_pendente",
        }
        assert isinstance(approved.json()["resposta"], str)
        assert approved.json()["confirmacoes_pendentes"] == []
        assert isinstance(approved.json()["auditoria_pendente"], bool)
        assert approved.json()["auditoria_pendente"] is False

        visitor_request = client.post(
            f"/sessoes/{session_id}/mensagens",
            json={"texto": f"visitor|{visitor['nome']}|{visitor['data']}"},
        )
        visitor_id = visitor_request.json()["confirmacoes_pendentes"][0]["id"]
        visitor_approval = client.post(
            f"/sessoes/{session_id}/confirmacoes",
            json={"id": visitor_id, "confirmado": True},
        )
        assert visitor_approval.status_code == 200, visitor_approval.text

        visitors = client.get("/apartamentos/101/visitantes")
        assert visitors.status_code == 200, visitors.text
        assert visitor in visitors.json()
        assert {"nome", "data"} <= next(
            row for row in visitors.json() if row["nome"] == visitor["nome"]
        ).keys()

        events = client.get(f"/sessoes/{session_id}/eventos")
        assert events.status_code == 200, events.text
        assert isinstance(events.json(), list)
        assert events.json() and all(isinstance(event, dict) for event in events.json())


def test_documented_not_found_and_conflict_statuses(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_id = new_session(client, "101")

        _assert_http_error(
            client.post("/sessoes", json={"apartamento": "999"}),
            422,
        )
        _assert_http_error(
            client.post(
                "/sessoes/missing-session/mensagens",
                json={"texto": "free|quadra|2098-05-16"},
            ),
            404,
        )
        _assert_http_error(
            client.post(
                "/sessoes/missing-session/confirmacoes",
                json={"id": "missing-confirmation", "confirmado": True},
            ),
            404,
        )
        _assert_http_error(client.get("/sessoes/missing-session/eventos"), 404)
        _assert_http_error(client.get("/apartamentos/999/reservas"), 404)
        _assert_http_error(client.get("/apartamentos/999/visitantes"), 404)
        _assert_http_error(
            client.post(
                f"/sessoes/{session_id}/confirmacoes",
                json={"id": "missing-confirmation", "confirmado": True},
            ),
            409,
        )


def test_session_creation_failure_returns_documented_500(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)

    class FailingSessionService:
        async def create_session(self, **kwargs):
            raise RuntimeError("injected session creation failure")

    app = create_app(
        store.database_path,
        runner=runner,
        session_service=FailingSessionService(),
    )
    with TestClient(app) as client:
        _assert_http_error(client.post("/sessoes", json={"apartamento": "101"}), 500)


def test_uninitialized_session_service_returns_documented_503(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    runner = DeterministicRunner(store)
    with create_client(store.database_path, runner) as client:
        runner.session_service = client.app.state.session_service
        session_id = new_session(client, "101")
        client.app.state.session_service = None

        _assert_http_error(
            client.post("/sessoes", json={"apartamento": "101"}),
            503,
        )
        _assert_http_error(
            client.post(
                f"/sessoes/{session_id}/mensagens",
                json={"texto": "free|quadra|2098-05-17"},
            ),
            503,
        )


def test_missing_google_api_key_returns_documented_503_without_model_call(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    app = create_app(tmp_path / "aurora.sqlite3")
    with TestClient(app) as client:
        session_id = new_session(client, "101")
        _assert_http_error(
            client.post(
                f"/sessoes/{session_id}/mensagens",
                json={"texto": "qual é o regulamento?"},
            ),
            503,
        )


def test_runner_failure_returns_documented_502(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")

    class FailingRunner:
        async def run_async(self, **kwargs):
            if False:
                yield None
            raise RuntimeError("injected runner failure")

    with create_client(store.database_path, FailingRunner()) as client:
        session_id = new_session(client, "101")
        _assert_http_error(
            client.post(
                f"/sessoes/{session_id}/mensagens",
                json={"texto": "free|quadra|2098-05-18"},
            ),
            502,
        )


def test_openapi_documents_paths_request_constraints_and_error_statuses(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    with create_client(store.database_path, ConcurrencyRunner()) as client:
        response = client.get("/openapi.json")
        assert response.status_code == 200, response.text
        schema = response.json()
        expected_errors = {
            ("/sessoes", "post"): {"422", "500", "503"},
            ("/sessoes/{session_id}/mensagens", "post"): {
                "404",
                "422",
                "502",
                "503",
            },
            ("/sessoes/{session_id}/confirmacoes", "post"): {
                "404",
                "409",
                "422",
            },
            ("/sessoes/{session_id}/eventos", "get"): {"404"},
            ("/apartamentos/{numero}/reservas", "get"): {"404"},
            ("/apartamentos/{numero}/visitantes", "get"): {"404"},
        }
        for (path, method), error_codes in expected_errors.items():
            operation = schema["paths"][path][method]
            success_code = "201" if path == "/sessoes" else "200"
            assert success_code in operation["responses"]
            assert error_codes <= operation["responses"].keys()
            for code in error_codes:
                error_schema = operation["responses"][code]
                assert error_schema["description"]
                detail_schema = error_schema["content"]["application/json"]["schema"]
                assert detail_schema["required"] == ["detail"]
                assert "detail" in detail_schema["properties"]
        assert "503" not in schema["paths"]["/sessoes/{session_id}/eventos"]["get"]["responses"]

        components = schema["components"]["schemas"]
        create_request = components["CreateSessionRequest"]
        assert create_request["required"] == ["apartamento"]
        assert create_request["properties"]["apartamento"]["type"] == "string"
        assert create_request["additionalProperties"] is False

        message_request = components["MessageRequest"]
        assert message_request["required"] == ["texto"]
        assert message_request["properties"]["texto"]["minLength"] == 1
        assert message_request["properties"]["texto"]["maxLength"] == 20_000
        assert message_request["additionalProperties"] is False

        confirmation_request = components["ConfirmationRequest"]
        assert confirmation_request["required"] == ["id", "confirmado"]
        assert confirmation_request["properties"]["id"]["minLength"] == 1
        assert confirmation_request["properties"]["id"]["maxLength"] == 100
        assert confirmation_request["properties"]["confirmado"]["type"] == "boolean"
        assert confirmation_request["additionalProperties"] is False
