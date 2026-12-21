from __future__ import annotations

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
        else:
            raise AssertionError(f"Unexpected test operation: {operation}")

        event = Event(
            author="residencial_aurora_agent",
            invocation_id=f"test-{session_id}-{target_date}",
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


def test_competing_approvals_both_succeed_but_only_one_booking_is_created(tmp_path):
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
        active = [
            row
            for apartment in ("101", "201")
            for row in client.get(f"/apartamentos/{apartment}/reservas").json()
            if row["area"] == "salao-de-festas" and row["data"] == day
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
