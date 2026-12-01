"""Migration älterer Datenbanken: fehlende Spalten werden ergänzt – auch mit Text-Standardwerten (z.B. leerer Text)."""

import sqlite3

from sqlalchemy import create_engine, inspect

import app.models  # noqa: F401 – Tabellen registrieren
from app.db import Base, _sql_default, migrate


def test_sql_default_quotes_text():
    assert _sql_default("") == "''" and _sql_default("0") == "0" and _sql_default("3") == "3"
    assert _sql_default("open") == "'open'" and _sql_default("it's") == "'it''s'"


def test_old_database_gets_new_columns(tmp_path):
    """Jede Spalte mit Standardwert fehlt in der „alten“ Datenbank – der Start ergänzt sie alle."""
    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    dropped = []
    con = sqlite3.connect(path)
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if column.server_default is None or column.primary_key:
                continue
            try:
                con.execute(f'ALTER TABLE "{table.name}" DROP COLUMN "{column.name}"')
                dropped.append((table.name, column.name))
            except sqlite3.OperationalError:
                pass  # z.B. indizierte Spalte – nicht entfernbar, dann eben nicht prüfen
    con.commit()
    con.close()
    assert ("contracts", "category") in dropped
    engine = create_engine(f"sqlite:///{path}")
    migrate(engine)
    insp = inspect(engine)
    for table, column in dropped:
        assert column in {c["name"] for c in insp.get_columns(table)}, (table, column)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO contracts (name, renewal_mode, notice_unit, notice_to, status) "
                             "VALUES ('Test', 'renews', 'months', 'term_end', 'active')")
        assert conn.exec_driver_sql("SELECT category FROM contracts").scalar() == ""


def test_invoices_without_document_migration_keeps_links(tmp_path):
    """Ältere Datenbank: invoices.document_id war Pflicht. Nach der Migration geht eine Rechnung ohne Dokument, die
    bestehenden Rechnungen bleiben unverändert, und Verweise (Zahlungszuordnungen) zeigen weiter auf „invoices“."""
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE documents (id INTEGER PRIMARY KEY, title VARCHAR);
        CREATE TABLE invoices (id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL UNIQUE REFERENCES documents(id)
            ON DELETE CASCADE, issuer VARCHAR, amount FLOAT, status VARCHAR, payment_method VARCHAR);
        CREATE TABLE payment_matches (id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id)
            ON DELETE CASCADE, tx_id VARCHAR);
        INSERT INTO documents VALUES (1, 'Rechnung');
        INSERT INTO invoices (id, document_id, issuer, amount, status, payment_method) VALUES (7, 1, 'Maler', 480.0, 'open', 'transfer');
        INSERT INTO payment_matches (id, invoice_id, tx_id) VALUES (1, 7, 't1');
    """)
    con.commit()
    con.close()
    engine = create_engine(f"sqlite:///{path}")
    migrate(engine)
    insp = inspect(engine)
    assert next(c for c in insp.get_columns("invoices") if c["name"] == "document_id")["nullable"]
    fk = insp.get_foreign_keys("payment_matches")
    assert fk and fk[0]["referred_table"] == "invoices"
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        assert conn.exec_driver_sql("SELECT issuer, amount, document_id FROM invoices WHERE id = 7").one() == ("Maler", 480.0, 1)
        conn.exec_driver_sql("INSERT INTO invoices (issuer, amount, status, payment_method) VALUES ('Bar', 50, 'open', 'other')")
        conn.exec_driver_sql("INSERT INTO payment_matches (invoice_id, tx_id, tx_group_id, tx_date, amount, counterparty, "
                             "description, score, reasons, state) VALUES (7, 't2', 'g', '2026-01-01', 1, '', '', 1, '', 'accepted')")
