from residencial_aurora import storage
from residencial_aurora.storage import DomainStore


def test_reservation_codes_are_not_reused_after_cancel_and_restore(tmp_path, monkeypatch):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    store.initialize()
    store.bind_session("session-101", "101")

    candidates = iter([0, 0, 1])
    monkeypatch.setattr(storage.secrets, "randbelow", lambda _upper: next(candidates))

    first = store.stage_reservation("session-101", "quadra", "2030-04-06")
    assert first["status"] == "confirmed"
    assert first["codigo"] == "RSV-1000"

    cancelled = store.cancel_reservation("session-101", "quadra", "2030-04-06")
    assert cancelled["status"] == "cancelled"
    store.restore_baseline()

    second = store.stage_reservation("session-101", "quadra", "2030-04-07")
    assert second["status"] == "confirmed"
    assert second["codigo"] == "RSV-1001"
    assert second["codigo"] != first["codigo"]
