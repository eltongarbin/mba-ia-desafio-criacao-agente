"""SQLite persistence and transactional domain invariants for Residencial Aurora."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "dados"
DEFAULT_DATABASE_PATH = PROJECT_ROOT / ".data" / "aurora.sqlite3"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


class DomainStore:
    """Owns business data, session-apartment bindings, and confirmation state."""

    def __init__(
        self,
        database_path: str | Path | None = None,
        data_dir: str | Path | None = None,
    ) -> None:
        configured_path = database_path or DEFAULT_DATABASE_PATH
        self.database_path = Path(configured_path).expanduser().resolve()
        self.data_dir = Path(data_dir or DEFAULT_DATA_DIR).resolve()
        self._initialize_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.database_path,
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create schema and load the supplied baseline once."""
        with self._initialize_lock:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            try:
                # ADK sessions and domain data share this SQLite file. WAL lets
                # readers proceed alongside the serialized API write flows.
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS apartments (
                        number TEXT PRIMARY KEY,
                        resident TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS areas (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        fee REAL NOT NULL CHECK (fee >= 0)
                    );
                    CREATE TABLE IF NOT EXISTS session_bindings (
                        session_id TEXT PRIMARY KEY,
                        apartment TEXT NOT NULL REFERENCES apartments(number),
                        created_at TEXT NOT NULL,
                        adk_event_count INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS reservations (
                        code TEXT PRIMARY KEY,
                        apartment TEXT NOT NULL REFERENCES apartments(number),
                        area_id TEXT NOT NULL REFERENCES areas(id),
                        date TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('active', 'cancelled')),
                        created_at TEXT NOT NULL,
                        cancelled_at TEXT
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_active_reservation_area_date
                        ON reservations(area_id, date) WHERE status = 'active';
                    CREATE TABLE IF NOT EXISTS reservation_code_registry (
                        code TEXT PRIMARY KEY,
                        allocated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS visitors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        apartment TEXT NOT NULL REFERENCES apartments(number),
                        name TEXT NOT NULL,
                        date TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(apartment, name, date)
                    );
                    CREATE TABLE IF NOT EXISTS confirmations (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES session_bindings(session_id),
                        action TEXT NOT NULL,
                        command_json TEXT NOT NULL,
                        details_json TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied')),
                        result_json TEXT,
                        created_at TEXT NOT NULL,
                        resolved_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS ix_confirmations_pending
                        ON confirmations(session_id, status, created_at);
                    CREATE TABLE IF NOT EXISTS confirmation_audit_outbox (
                        confirmation_id TEXT PRIMARY KEY REFERENCES confirmations(id),
                        session_id TEXT NOT NULL REFERENCES session_bindings(session_id),
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        delivered_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS ix_confirmation_audit_outbox_pending
                        ON confirmation_audit_outbox(session_id, delivered_at, created_at);
                    CREATE TABLE IF NOT EXISTS session_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL REFERENCES session_bindings(session_id),
                        sequence INTEGER NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(session_id, sequence)
                    );
                    CREATE TABLE IF NOT EXISTS metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
            finally:
                conn.close()
            self._seed_if_empty()

    def _read_json(self, filename: str) -> list[dict[str, Any]]:
        with (self.data_dir / filename).open(encoding="utf-8") as stream:
            value = json.load(stream)
        if not isinstance(value, list):
            raise ValueError(f"Expected a JSON array in {filename}")
        return value

    def _seed_if_empty(self) -> None:
        with self._transaction() as conn:
            seeded = conn.execute(
                "SELECT value FROM metadata WHERE key = 'baseline_seeded'"
            ).fetchone()
            if seeded:
                return

            apartments = self._read_json("apartamentos.json")
            areas = self._read_json("areas.json")
            reservations = self._read_json("reservas.json")
            visitors = self._read_json("visitantes.json")
            now = _now()

            conn.executemany(
                "INSERT OR IGNORE INTO apartments(number, resident) VALUES (?, ?)",
                [(str(item["numero"]), item["morador"]) for item in apartments],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO areas(id, name, fee) VALUES (?, ?, ?)",
                [(item["id"], item["nome"], float(item["taxa"])) for item in areas],
            )
            for reservation in reservations:
                code = str(reservation["codigo"])
                conn.execute(
                    "INSERT OR IGNORE INTO reservation_code_registry(code, allocated_at) VALUES (?, ?)",
                    (code, now),
                )
                conn.execute(
                    """INSERT OR IGNORE INTO reservations
                       (code, apartment, area_id, date, status, created_at)
                       VALUES (?, ?, ?, ?, 'active', ?)""",
                    (
                        code,
                        str(reservation["apartamento"]),
                        reservation["area"],
                        date.fromisoformat(reservation["data"]).isoformat(),
                        now,
                    ),
                )
            conn.executemany(
                """INSERT OR IGNORE INTO visitors(apartment, name, date, created_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    (
                        str(visitor["apartamento"]),
                        visitor["nome"],
                        date.fromisoformat(visitor["data"]).isoformat(),
                        now,
                    )
                    for visitor in visitors
                ],
            )
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES ('baseline_seeded', 'true')"
            )

    def restore_baseline(self) -> None:
        """Restore baseline domain rows without deleting history or code allocations."""
        apartments = self._read_json("apartamentos.json")
        areas = self._read_json("areas.json")
        reservations = self._read_json("reservas.json")
        visitors = self._read_json("visitantes.json")
        now = _now()
        with self._transaction() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO apartments(number, resident) VALUES (?, ?)",
                [(str(item["numero"]), item["morador"]) for item in apartments],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO areas(id, name, fee) VALUES (?, ?, ?)",
                [(item["id"], item["nome"], float(item["taxa"])) for item in areas],
            )
            conn.execute("DELETE FROM reservations")
            conn.execute("DELETE FROM visitors")
            for reservation in reservations:
                code = str(reservation["codigo"])
                conn.execute(
                    "INSERT OR IGNORE INTO reservation_code_registry(code, allocated_at) VALUES (?, ?)",
                    (code, now),
                )
                conn.execute(
                    """INSERT INTO reservations
                       (code, apartment, area_id, date, status, created_at)
                       VALUES (?, ?, ?, ?, 'active', ?)""",
                    (
                        code,
                        str(reservation["apartamento"]),
                        reservation["area"],
                        date.fromisoformat(reservation["data"]).isoformat(),
                        now,
                    ),
                )
            conn.executemany(
                """INSERT INTO visitors(apartment, name, date, created_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    (
                        str(visitor["apartamento"]),
                        visitor["nome"],
                        date.fromisoformat(visitor["data"]).isoformat(),
                        now,
                    )
                    for visitor in visitors
                ],
            )
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES ('baseline_seeded', 'true')"
            )

    def has_apartment(self, apartment: str) -> bool:
        with self._connection() as conn:
            return conn.execute(
                "SELECT 1 FROM apartments WHERE number = ?", (str(apartment),)
            ).fetchone() is not None

    def bind_session(self, session_id: str, apartment: str) -> None:
        with self._transaction() as conn:
            if not conn.execute(
                "SELECT 1 FROM apartments WHERE number = ?", (str(apartment),)
            ).fetchone():
                raise ValueError("Unknown apartment")
            conn.execute(
                "INSERT INTO session_bindings(session_id, apartment, created_at) VALUES (?, ?, ?)",
                (session_id, str(apartment), _now()),
            )

    def unbind_session(self, session_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM session_bindings WHERE session_id = ?", (session_id,))

    def session_apartment(self, session_id: str) -> str | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT apartment FROM session_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return str(row["apartment"]) if row else None

    def session_exists(self, session_id: str) -> bool:
        return self.session_apartment(session_id) is not None

    def get_area(self, area: str) -> dict[str, Any] | None:
        normalized = normalize(area)
        with self._connection() as conn:
            rows = conn.execute("SELECT id, name, fee FROM areas").fetchall()
        for row in rows:
            if normalized in {normalize(row["id"]), normalize(row["name"])}:
                return {"id": row["id"], "nome": row["name"], "taxa": float(row["fee"])}
        return None

    def _is_area_available(
        self, conn: sqlite3.Connection, area_id: str, target_date: str
    ) -> bool:
        return conn.execute(
            """SELECT 1 FROM reservations
               WHERE area_id = ? AND date = ? AND status = 'active'""",
            (area_id, target_date),
        ).fetchone() is None

    def stage_reservation(
        self, session_id: str, area: str, target_date: str
    ) -> dict[str, Any]:
        parsed_date = date.fromisoformat(target_date).isoformat()
        area_record = self.get_area(area)
        if not area_record:
            return {"status": "invalid_area"}
        with self._transaction() as conn:
            binding = conn.execute(
                "SELECT apartment FROM session_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not binding:
                return {"status": "unknown_session"}
            if not self._is_area_available(conn, area_record["id"], parsed_date):
                return {"status": "unavailable", "area": area_record["id"], "data": parsed_date}
            if area_record["taxa"] <= 0:
                reservation = self._create_reservation_locked(
                    conn, str(binding["apartment"]), area_record["id"], parsed_date
                )
                if reservation is None:
                    return {"status": "unavailable", "area": area_record["id"], "data": parsed_date}
                return {"status": "confirmed", **reservation}

            confirmation_id = str(uuid.uuid4())
            details = {"area": area_record["id"], "data": parsed_date}
            command = {"area_id": area_record["id"], "date": parsed_date}
            conn.execute(
                """INSERT INTO confirmations
                   (id, session_id, action, command_json, details_json, status, created_at)
                   VALUES (?, ?, 'reservar_area', ?, ?, 'pending', ?)""",
                (confirmation_id, session_id, _json(command), _json(details), _now()),
            )
            return {
                "status": "pending_confirmation",
                "confirmation_id": confirmation_id,
                "action": "reservar_area",
                "details": details,
            }

    def stage_visitor(
        self, session_id: str, name: str, target_date: str
    ) -> dict[str, Any]:
        parsed_date = date.fromisoformat(target_date).isoformat()
        clean_name = " ".join(name.split())
        if not clean_name:
            return {"status": "invalid_name"}
        with self._transaction() as conn:
            if not conn.execute(
                "SELECT 1 FROM session_bindings WHERE session_id = ?", (session_id,)
            ).fetchone():
                return {"status": "unknown_session"}
            confirmation_id = str(uuid.uuid4())
            details = {"nome": clean_name, "data": parsed_date}
            command = {"name": clean_name, "date": parsed_date}
            conn.execute(
                """INSERT INTO confirmations
                   (id, session_id, action, command_json, details_json, status, created_at)
                   VALUES (?, ?, 'autorizar_visitante', ?, ?, 'pending', ?)""",
                (confirmation_id, session_id, _json(command), _json(details), _now()),
            )
            return {
                "status": "pending_confirmation",
                "confirmation_id": confirmation_id,
                "action": "autorizar_visitante",
                "details": details,
            }

    def pending_confirmations(self, session_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT id, action, details_json FROM confirmations
                   WHERE session_id = ? AND status = 'pending' ORDER BY created_at, id""",
                (session_id,),
            ).fetchall()
        return [
            {"id": row["id"], "acao": row["action"], "detalhes": json.loads(row["details_json"])}
            for row in rows
        ]

    def _allocate_code(self, conn: sqlite3.Connection) -> str:
        for _ in range(10_000):
            code = f"RSV-{secrets.randbelow(9000) + 1000}"
            try:
                conn.execute(
                    "INSERT INTO reservation_code_registry(code, allocated_at) VALUES (?, ?)",
                    (code, _now()),
                )
            except sqlite3.IntegrityError:
                continue
            return code
        raise RuntimeError("Unable to allocate a unique reservation code")

    def _create_reservation_locked(
        self, conn: sqlite3.Connection, apartment: str, area_id: str, target_date: str
    ) -> dict[str, Any] | None:
        if not self._is_area_available(conn, area_id, target_date):
            return None
        code = self._allocate_code(conn)
        try:
            conn.execute(
                """INSERT INTO reservations
                   (code, apartment, area_id, date, status, created_at)
                   VALUES (?, ?, ?, ?, 'active', ?)""",
                (code, apartment, area_id, target_date, _now()),
            )
        except sqlite3.IntegrityError:
            # This is a defensive fallback; the partial unique index is authoritative.
            return None
        return {"codigo": code, "area": area_id, "data": target_date}

    def cancel_reservation(
        self, session_id: str, area: str, target_date: str
    ) -> dict[str, Any]:
        parsed_date = date.fromisoformat(target_date).isoformat()
        area_record = self.get_area(area)
        if not area_record:
            return {"status": "not_found"}
        with self._transaction() as conn:
            binding = conn.execute(
                "SELECT apartment FROM session_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not binding:
                return {"status": "unknown_session"}
            row = conn.execute(
                """SELECT code FROM reservations
                   WHERE apartment = ? AND area_id = ? AND date = ? AND status = 'active'""",
                (str(binding["apartment"]), area_record["id"], parsed_date),
            ).fetchone()
            if not row:
                return {"status": "not_found"}
            conn.execute(
                "UPDATE reservations SET status = 'cancelled', cancelled_at = ? WHERE code = ?",
                (_now(), row["code"]),
            )
        return {"status": "cancelled", "area": area_record["id"], "data": parsed_date}

    def list_reservations(self, apartment: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT r.code, r.area_id, r.date FROM reservations r
                   WHERE r.apartment = ? AND r.status = 'active'
                   ORDER BY r.date, r.area_id, r.code""",
                (str(apartment),),
            ).fetchall()
        return [
            {"codigo": row["code"], "area": row["area_id"], "data": row["date"]}
            for row in rows
        ]

    def list_visitors(self, apartment: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT name, date FROM visitors WHERE apartment = ?
                   ORDER BY date, name, id""",
                (str(apartment),),
            ).fetchall()
        return [{"nome": row["name"], "data": row["date"]} for row in rows]

    def confirm(self, session_id: str, confirmation_id: str, approve: bool) -> dict[str, Any] | None:
        """Resolve a pending command once; return None for invalid or resolved IDs."""
        with self._transaction() as conn:
            row = conn.execute(
                """SELECT c.*, b.apartment FROM confirmations c
                   JOIN session_bindings b ON b.session_id = c.session_id
                   WHERE c.id = ? AND c.session_id = ? AND c.status = 'pending'""",
                (confirmation_id, session_id),
            ).fetchone()
            if not row:
                return None

            command = json.loads(row["command_json"])
            details = json.loads(row["details_json"])
            result: dict[str, Any]
            if not approve:
                result = {"status": "denied", "action": row["action"], "details": details}
                state = "denied"
            elif row["action"] == "reservar_area":
                reservation = self._create_reservation_locked(
                    conn,
                    str(row["apartment"]),
                    command["area_id"],
                    command["date"],
                )
                if reservation is None:
                    result = {"status": "unavailable", "action": row["action"], "details": details}
                else:
                    result = {"status": "confirmed", "action": row["action"], **reservation}
                state = "approved"
            elif row["action"] == "autorizar_visitante":
                conn.execute(
                    """INSERT OR IGNORE INTO visitors(apartment, name, date, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (str(row["apartment"]), command["name"], command["date"], _now()),
                )
                result = {
                    "status": "confirmed",
                    "action": row["action"],
                    "nome": command["name"],
                    "data": command["date"],
                }
                state = "approved"
            else:
                raise RuntimeError(f"Unknown pending action: {row['action']}")

            resolved_at = _now()
            conn.execute(
                """UPDATE confirmations SET status = ?, result_json = ?, resolved_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (state, _json(result), resolved_at, confirmation_id),
            )
            audit = {
                "tipo": "decisao_confirmacao",
                "id": confirmation_id,
                "decisao": "aprovada" if approve else "negada",
                "resultado": result,
            }
            conn.execute(
                """INSERT INTO confirmation_audit_outbox
                   (confirmation_id, session_id, payload_json, created_at)
                   VALUES (?, ?, ?, ?)""",
                (confirmation_id, session_id, _json(audit), resolved_at),
            )
            return result

    def pending_confirmation_audits(
        self, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        query = """SELECT confirmation_id, session_id, payload_json
                   FROM confirmation_audit_outbox WHERE delivered_at IS NULL"""
        params: tuple[Any, ...] = ()
        if session_id is not None:
            query += " AND session_id = ?"
            params = (session_id,)
        query += " ORDER BY created_at, confirmation_id"
        with self._connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            {
                "confirmation_id": row["confirmation_id"],
                "session_id": row["session_id"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]

    def mark_confirmation_audit_delivered(self, confirmation_id: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                """UPDATE confirmation_audit_outbox SET delivered_at = ?
                   WHERE confirmation_id = ? AND delivered_at IS NULL""",
                (_now(), confirmation_id),
            )

    def confirmation_audit_pending(self, confirmation_id: str) -> bool:
        with self._connection() as conn:
            row = conn.execute(
                """SELECT 1 FROM confirmation_audit_outbox
                   WHERE confirmation_id = ? AND delivered_at IS NULL""",
                (confirmation_id,),
            ).fetchone()
        return row is not None

    def adk_event_count(self, session_id: str) -> int:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT adk_event_count FROM session_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return int(row["adk_event_count"])

    def sync_adk_events(self, session_id: str, events: list[dict[str, Any]]) -> None:
        """Persist only ADK events not yet copied into the public event ledger."""
        with self._transaction() as conn:
            binding = conn.execute(
                "SELECT adk_event_count FROM session_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if binding is None:
                raise KeyError(session_id)
            count = int(binding["adk_event_count"])
            if count > len(events):
                raise RuntimeError("ADK event history moved backwards")
            next_sequence = conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 AS next FROM session_events WHERE session_id = ?",
                (session_id,),
            ).fetchone()["next"]
            for event in events[count:]:
                conn.execute(
                    """INSERT INTO session_events(session_id, sequence, payload_json, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (session_id, next_sequence, _json(event), _now()),
                )
                next_sequence += 1
            conn.execute(
                "UPDATE session_bindings SET adk_event_count = ? WHERE session_id = ?",
                (len(events), session_id),
            )

    def list_events(self, session_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM session_events WHERE session_id = ? ORDER BY sequence",
                (session_id,),
            ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def all_codes(self) -> set[str]:
        with self._connection() as conn:
            return {row["code"] for row in conn.execute("SELECT code FROM reservation_code_registry")}
