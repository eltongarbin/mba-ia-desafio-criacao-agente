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


def test_confirmation_resolution_and_audit_outbox_are_atomic(tmp_path):
    store = DomainStore(tmp_path / "aurora.sqlite3")
    store.initialize()
    store.bind_session("session-101", "101")
    staged = store.stage_reservation("session-101", "salao-de-festas", "2030-04-20")
    confirmation_id = staged["confirmation_id"]

    with store._connection() as conn:
        conn.execute(
            """CREATE TRIGGER reject_confirmation_audit BEFORE INSERT
               ON confirmation_audit_outbox
               BEGIN SELECT RAISE(ABORT, 'injected outbox failure'); END"""
        )
    try:
        try:
            store.confirm("session-101", confirmation_id, approve=True)
        except Exception as error:
            assert "injected outbox failure" in str(error)
        else:
            raise AssertionError("Expected the outbox insert to abort confirmation")
    finally:
        with store._connection() as conn:
            conn.execute("DROP TRIGGER reject_confirmation_audit")

    assert len(store.pending_confirmations("session-101")) == 1
    assert store.pending_confirmation_audits() == []
    assert not any(
        row["area"] == "salao-de-festas" and row["data"] == "2030-04-20"
        for row in store.list_reservations("101")
    )

    result = store.confirm("session-101", confirmation_id, approve=True)
    assert result is not None and result["status"] == "confirmed"
    pending = store.pending_confirmation_audits("session-101")
    assert len(pending) == 1
    assert pending[0]["confirmation_id"] == confirmation_id
    assert pending[0]["payload"]["tipo"] == "decisao_confirmacao"
    assert pending[0]["payload"]["id"] == confirmation_id
    assert store.confirmation_audit_pending(confirmation_id)

    store.mark_confirmation_audit_delivered(confirmation_id)
    assert not store.confirmation_audit_pending(confirmation_id)
    assert store.pending_confirmation_audits() == []
