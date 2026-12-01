"""Schnittstelle /api/faellig (für das Firefly Dashboard) und Rechnungen ohne Dokument."""

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import events, payments
from app.db import session_scope
from app.firefly import Transaction
from app.main import create_app
from app.models import Contract, Document, Invoice, Notice, PaymentMatch, ReceiptCheck
from tests.test_pipeline import run_all

TODAY = date.today()
FIELDS = {"key", "art", "titel", "empfaenger", "betrag", "faellig", "ueberfaellig", "zahlungsart", "iban", "rechnungsnr",
          "teilbezahlt", "ohne_dokument", "link"}


@pytest.fixture
def client(settings, mock_api):
    settings.api_token = "geheim"
    app = create_app(settings, start_worker=False)
    with TestClient(app) as c:
        run_all(session_scope, settings)
        yield c


def doc_invoice(s, doc_id, title, **kw):
    doc = Document(id=doc_id, title=title, correspondent=kw.pop("correspondent", None), kind="invoice", tags=[],
                   review_state="confirmed")
    doc.invoice = Invoice(**{"status": "open", "payment_method": "transfer", **kw})
    s.add(doc)
    return doc.invoice


def test_token(client, settings):
    assert client.get("/api/faellig").status_code == 403
    assert client.get("/api/faellig?token=falsch").status_code == 403
    assert client.get("/api/faellig", headers={"Authorization": "Bearer falsch"}).status_code == 403
    assert client.get("/api/faellig", headers={"Authorization": "Bearer geheim"}).status_code == 200
    assert client.get("/api/faellig?token=geheim").status_code == 200
    settings.api_token = ""
    r = client.get("/api/faellig?token=geheim")
    assert r.status_code == 403 and "nicht eingerichtet" in r.json()["fehler"]


def test_due_payments(client):
    with session_scope() as s:
        doc_invoice(s, 801, "Malerrechnung", correspondent="Malerbetrieb Muster GmbH", issuer="Malerbetrieb Muster",
                    amount=480.0, due_date=TODAY + timedelta(days=14), iban="DE00123456789000000000",
                    invoice_number="R-2026-0815")
        doc_invoice(s, 802, "Alte Rechnung", issuer="Druckerei", amount=55.0, due_date=TODAY - timedelta(days=200))
        doc_invoice(s, 803, "Bezahlt", issuer="Bäcker", amount=12.0, due_date=TODAY + timedelta(days=3), status="paid")
        doc_invoice(s, 804, "Stromabschlag", issuer="Stadtwerke", amount=78.0, due_date=TODAY + timedelta(days=5),
                    payment_method="debit")
        doc_invoice(s, 805, "Möbel", issuer="Möbelhaus", amount=300.0, paid_amount=100.0, due_date=TODAY + timedelta(days=20))
        doc_invoice(s, 806, "Später", issuer="Versicherung", amount=90.0, due_date=TODAY + timedelta(days=90))
        s.add(Invoice(document_id=None, issuer="Fliesenleger Bar", amount=650.0, due_date=TODAY + timedelta(days=7),
                      payment_method="other", status="open"))
        obligation = Contract(name="ESt-Vorauszahlung", provider="Finanzamt", category="notice", status="active")
        s.add(obligation)
        s.flush()
        notice = Document(id=807, title="Steuerbescheid", kind="notice", tags=[], review_state="confirmed")
        notice.notice = Notice(contract_id=obligation.id, authority="Finanzamt Musterstadt", balance_kind="payment",
                               balance_amount=1234.56, balance_due=TODAY + timedelta(days=30), reference="123/456/78901",
                               prepayment_amount=850.0, prepayment_interval=3, prepayment_from=TODAY + timedelta(days=10))
        s.add(notice)
    data = client.get("/api/faellig?token=geheim").json()
    assert data["version"] == 1 and data["stand"][:10] == TODAY.isoformat()
    posten = data["posten"]
    assert all(set(p) == FIELDS for p in posten)
    by = {p["titel"]: p for p in posten}
    assert set(by) == {"Malerbetrieb Muster", "Druckerei", "Stadtwerke", "Möbelhaus", "Fliesenleger Bar",
                       "Finanzamt Musterstadt", "ESt-Vorauszahlung"}  # nicht: bezahlt, zu spät fällig
    maler = by["Malerbetrieb Muster"]
    assert maler == {**maler, "art": "rechnung", "empfaenger": "Malerbetrieb Muster", "betrag": 480.0,
                     "faellig": (TODAY + timedelta(days=14)).isoformat(), "ueberfaellig": False, "zahlungsart": "transfer",
                     "iban": "DE00 1234 5678 9000 0000 00", "rechnungsnr": "R-2026-0815", "teilbezahlt": False,
                     "ohne_dokument": False, "link": "/documents/801"}
    assert maler["key"].startswith("invoice:")
    assert by["Druckerei"]["ueberfaellig"] is True  # überfällig: immer enthalten, egal wie alt
    assert by["Stadtwerke"]["zahlungsart"] == "debit"  # Lastschriften auch
    assert by["Möbelhaus"]["betrag"] == 200.0 and by["Möbelhaus"]["teilbezahlt"] is True  # Rest nach Teilzahlung
    bar = by["Fliesenleger Bar"]
    assert bar["ohne_dokument"] is True and bar["link"].startswith("/invoices/") and bar["zahlungsart"] == "other"
    assert by["Finanzamt Musterstadt"]["art"] == "nachzahlung" and by["Finanzamt Musterstadt"]["betrag"] == 1234.56
    vz = by["ESt-Vorauszahlung"]
    assert vz["art"] == "vorauszahlung" and vz["betrag"] == 850.0 and vz["link"].startswith("/contracts/")
    assert vz["ohne_dokument"] is False and vz["rechnungsnr"] == "123/456/78901"
    assert [p["faellig"] for p in posten] == sorted(p["faellig"] for p in posten)
    # stabile Schlüssel
    assert [p["key"] for p in client.get("/api/faellig?token=geheim").json()["posten"]] == [p["key"] for p in posten]
    # Zeitraum
    titles = {p["titel"] for p in client.get("/api/faellig?token=geheim&tage=120").json()["posten"]}
    assert "Versicherung" in titles
    short = {p["titel"] for p in client.get("/api/faellig?token=geheim&tage=6").json()["posten"]}
    assert short == {"Druckerei", "Stadtwerke"}


def test_invoice_without_document(client, settings):
    """Anlegen, in Liste/Übersicht/Kalender, Zahlungsabgleich, Teilzahlung, bezahlt von Hand, löschen."""
    r = client.post("/invoices/new", data={"issuer": "Malerbetrieb Muster", "amount": "480,00",
                                           "due_date": (TODAY + timedelta(days=10)).isoformat(), "payment_method": "transfer",
                                           "iban": "DE00 1234 5678 9000 0000 00", "invoice_number": "R-77", "notes": "Flur"})
    assert "Rechnung ohne Dokument angelegt" in r.text and "Malerbetrieb Muster" in r.text
    with session_scope() as s:
        inv = s.query(Invoice).filter_by(issuer="Malerbetrieb Muster").one()
        inv_id = inv.id
        assert inv.document_id is None and inv.amount == 480.0 and inv.iban == "DE00123456789000000000" and inv.notes == "Flur"
        ev = next(e for e in events.collect(s, TODAY) if e.key == f"invoice:{inv_id}")
        assert ev.url == f"/invoices/{inv_id}" and ev.amount == 480.0
    page = client.get("/invoices").text
    assert f'href="/invoices/{inv_id}"' in page and "ohne Dokument" in page and "+ Rechnung ohne Dokument" in page
    assert "Malerbetrieb Muster" in client.get("/").text
    assert "Bitte einen Empfänger" in client.post("/invoices/new", data={"issuer": "", "amount": "1"}).text
    # Zahlungsabgleich: Betrag + Rechnungsnummer → Vorschlag, übernehmen über die Detailseite
    tx = Transaction(journal_id="m1", group_id="gm1", date=TODAY, amount=480.0, counterparty="Malerbetrieb Muster",
                     iban=None, description="R-77", text="R-77")
    with session_scope() as s:
        payments.match(s, [tx], settings)
        m = s.query(PaymentMatch).filter_by(tx_id="m1").one()
        match_id = m.id
    assert "Vorschlag aus dem Zahlungsabgleich" in client.get(f"/invoices/{inv_id}").text
    client.post(f"/payments/{match_id}/accept", data={"back": f"/invoices/{inv_id}"})
    with session_scope() as s:
        assert s.get(Invoice, inv_id).status == "paid"
        s.add(ReceiptCheck(tx_id="m1", tx_group_id="gm1", tx_date=TODAY, amount=480.0, counterparty="Maler", state="missing"))
        from app import receipts
        receipts.sync_payments(s)
    with session_scope() as s:
        assert s.query(ReceiptCheck).filter_by(tx_id="m1").one().state == "linked"  # auf der Belegseite belegt
    # Zahlung lösen, Teilzahlung von Hand, Rest, bezahlt von Hand
    client.post(f"/invoices/{inv_id}/payment", data={"remove": "m1"})
    import json
    part = json.dumps({"id": "p1", "g": "gp1", "d": TODAY.isoformat(), "a": 200.0, "c": "Maler", "t": "Anzahlung"})
    r = client.post(f"/invoices/{inv_id}/payment", data={"tx": part, "partial": "1"})
    assert "noch offen: 280,00 €" in r.text
    data = client.get("/api/faellig?token=geheim").json()["posten"]
    mine = next(p for p in data if p["key"] == f"invoice:{inv_id}")
    assert mine["ohne_dokument"] and mine["betrag"] == 280.0 and mine["teilbezahlt"]
    client.post(f"/invoices/{inv_id}/paid", data={"back": f"/invoices/{inv_id}"})
    with session_scope() as s:
        assert s.get(Invoice, inv_id).status == "paid"
    # bearbeiten und löschen
    client.post(f"/invoices/{inv_id}", data={"action": "save", "issuer": "Maler Muster", "amount": "500",
                                             "payment_method": "debit"})
    with session_scope() as s:
        assert s.get(Invoice, inv_id).issuer == "Maler Muster" and s.get(Invoice, inv_id).payment_method == "debit"
    r = client.post(f"/invoices/{inv_id}", data={"action": "delete"})
    assert "gelöscht" in r.text
    with session_scope() as s:
        assert s.get(Invoice, inv_id) is None and not s.query(PaymentMatch).filter_by(invoice_id=inv_id).count()


def test_pages_with_invoices_without_document(client, settings):
    """Keine Seite stolpert über eine Rechnung ohne Dokument (offen mit Vorschlag, bezahlt, mit Mahnungs-Auswahl)."""
    with session_scope() as s:
        open_inv = Invoice(document_id=None, issuer="Handwerker", amount=99.0, due_date=TODAY - timedelta(days=3), status="open")
        paid_inv = Invoice(document_id=None, issuer="Privat", amount=20.0, due_date=TODAY, status="paid", paid_on=TODAY)
        s.add_all([open_inv, paid_inv])
        s.flush()
        s.add(PaymentMatch(invoice_id=open_inv.id, tx_id="x1", tx_group_id="gx1", tx_date=TODAY, amount=99.0,
                           counterparty="Handwerker", description="", score=70, reasons="Betrag, Empfänger", state="suggested"))
        s.add(ReceiptCheck(tx_id="x2", tx_group_id="gx2", tx_date=TODAY, amount=20.0, counterparty="Privat", state="linked",
                           note="über den Zahlungsabgleich"))
        ids = (open_inv.id, paid_inv.id)
    settings.ics_token = "cal"
    for path in ["/", "/invoices", "/invoices?status=all", "/invoices?status=paid", "/invoices?status=partial", "/bulk",
                 "/receipts?state=linked", "/receipts", "/local-data", "/contracts", "/recurring", "/history", "/system",
                 f"/invoices/{ids[0]}", f"/invoices/{ids[1]}", "/invoices/new", "/calendar.ics?token=cal",
                 "/api/faellig?token=geheim"]:
        r = client.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[-500:])
    assert "Handwerker" in client.get("/bulk").text


def test_invoice_list_filter_without_document(client):
    with session_scope() as s:
        doc_invoice(s, 820, "Stromrechnung", issuer="Stadtwerke", amount=78.0, due_date=TODAY + timedelta(days=5))
        s.add(Invoice(document_id=None, issuer="Fliesenleger", amount=650.0, due_date=TODAY, status="open"))
        s.add(Invoice(document_id=None, issuer="Privatdarlehen", amount=100.0, status="paid", paid_on=TODAY))
    page = client.get("/invoices").text
    assert "ohne Dokument (2)" in page and "Stadtwerke" in page and "Fliesenleger" in page
    page = client.get("/invoices?status=open&doc=none").text
    assert "Fliesenleger" in page and "Stadtwerke</a>" not in page and "Privatdarlehen" not in page
    assert "status=paid&amp;doc=none" in page  # Reiter behalten den Filter
    page = client.get("/invoices?status=all&doc=none").text
    assert "Fliesenleger" in page and "Privatdarlehen" in page and "Stadtwerke</a>" not in page
    page = client.get("/invoices?status=all&doc=with").text
    assert "Stadtwerke" in page and "Fliesenleger</a>" not in page
