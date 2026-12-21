from types import SimpleNamespace

from residencial_aurora.regulation import Regulation
from residencial_aurora.storage import DomainStore
from residencial_aurora.tools import make_tools


class SessionContext:
    def __init__(self, session_id: str):
        self.session = SimpleNamespace(id=session_id)

    def get_invocation_context(self):
        return SimpleNamespace(session=self.session)


def test_tools_read_and_write_only_for_the_apartment_bound_to_session(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    store.initialize()
    store.bind_session("session-101", "101")
    store.bind_session("session-302", "302")
    tools = make_tools(store, Regulation())

    apartment_101_reservations = tools["list_my_reservations"](SessionContext("session-101"))
    assert apartment_101_reservations["reservas"] == [
        {"codigo": "RSV-1377", "area": "quadra", "data": "2030-03-09"}
    ]
    apartment_101_visitors = tools["list_my_visitors"](SessionContext("session-101"))
    assert "Marina Duarte" not in str(apartment_101_visitors)

    apartment_302_visitors = tools["list_my_visitors"](SessionContext("session-302"))
    assert "Marina Duarte" in str(apartment_302_visitors)

    occupied = tools["reserve_area"](
        "salao-de-festas", "2030-03-16", SessionContext("session-101")
    )
    assert occupied["status"] == "unavailable"
    assert "RSV-4821" not in str(occupied)
    assert "302" not in str(occupied)

    created = tools["reserve_area"](
        "quadra", "2030-04-06", SessionContext("session-101")
    )
    assert created["status"] == "confirmed"
    assert any(
        reservation["codigo"] == created["reservation"]
        for reservation in store.list_reservations("101")
    )
    assert all(
        reservation["codigo"] != created["reservation"]
        for reservation in store.list_reservations("302")
    )
