"""Schnittstelle /api/faellig (für das Firefly Dashboard) und Rechnungen ohne Dokument."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import events, payments
from app.db import session_scope
from app.firefly import Transaction
from app.main import create_app
from app.models import Contract, Document, Invoice, Notice, PaymentMatch, ReceiptCheck
from tests.test_pipeline import run_all

TODAY = datetime.now(ZoneInfo("Europe/Berlin")).date()  # wie die App (Zeitzone der Einstellungen), nicht UTC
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


def test_due_payments_without_due_date(client):
    """`ohne_datum=1`: offene Rechnungen ohne Fälligkeit mit `faellig: null` am Ende – ohne den Parameter nicht."""
    with session_scope() as s:
        doc_invoice(s, 811, "Bald", issuer="Bäckerei", amount=10.0, due_date=TODAY + timedelta(days=2))
        doc_invoice(s, 812, "Ohne Datum", issuer="Schreinerei", amount=210.0)
        s.add(Invoice(document_id=None, issuer="Nachbar", amount=40.0, status="open"))
    plain = client.get("/api/faellig?token=geheim").json()["posten"]
    assert "Bäckerei" in {p["titel"] for p in plain} and all(p["faellig"] for p in plain)
    posten = client.get("/api/faellig?token=geheim&ohne_datum=1").json()["posten"]
    assert posten[:len(plain)] == plain  # Datierte unverändert vorn
    undated = {p["titel"]: p for p in posten if p["faellig"] is None}
    assert set(undated) == {"Schreinerei", "Nachbar"} and all(not p["ueberfaellig"] for p in undated.values())
    assert all(set(p) == FIELDS for p in posten) and undated["Nachbar"]["ohne_dokument"] is True
    assert [p["faellig"] for p in posten[-2:]] == [None, None]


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
    assert "Fliesenleger</a>" in page and "Stadtwerke</a>" not in page and "Privatdarlehen</a>" not in page
    assert "status=paid&amp;doc=none" in page  # Reiter behalten den Filter
    page = client.get("/invoices?status=all&doc=none").text
    assert "Fliesenleger</a>" in page and "Privatdarlehen</a>" in page and "Stadtwerke</a>" not in page
    page = client.get("/invoices?status=all&doc=with").text
    assert "Stadtwerke" in page and "Fliesenleger</a>" not in page



def test_invoice_list_filter_by_sender_and_date_and_bulk_paid(client):
    """Filter nach Absender und Datum; alle alten offenen Rechnungen eines Absenders gesammelt als bezahlt markieren."""
    with session_scope() as s:
        doc_invoice(s, 830, "Abschlag Jan", correspondent="Stadtwerke Musterstadt", issuer="Stadtwerke", amount=78.0,
                    invoice_date=date(2024, 1, 5), due_date=date(2024, 1, 20))
        doc_invoice(s, 831, "Abschlag Feb", correspondent="Stadtwerke Musterstadt", issuer="Stadtwerke", amount=78.0,
                    invoice_date=date(2024, 2, 5), due_date=date(2024, 2, 20))
        doc_invoice(s, 832, "Abschlag neu", issuer="Stadtwerke", amount=80.0, invoice_date=TODAY, due_date=TODAY + timedelta(days=10))
        doc_invoice(s, 833, "Druckerei alt", issuer="Druckerei", amount=55.0, invoice_date=date(2024, 1, 9))
        s.add(Invoice(document_id=None, issuer="Stadtwerke Bar", amount=10.0, invoice_date=date(2024, 3, 1), status="open"))
    page = client.get("/invoices?status=open&absender=stadtwerke&bis=2024-12-31").text
    assert page.count('class="inv-pick"') == 3 and "Druckerei alt" not in page and "Abschlag neu" not in page
    assert 'list="inv-issuers"' in page and 'href="/invoices?status=paid&amp;absender=stadtwerke&amp;bis=2024-12-31"' in page
    assert client.get("/invoices?status=open&von=2024-02-01&bis=2024-02-28").text.count('class="inv-pick"') == 1
    with session_scope() as s:
        ids = [i.id for i in s.query(Invoice).filter(Invoice.issuer.like("Stadtwerke%"), Invoice.invoice_date < date(2025, 1, 1))]
    back = "/invoices?status=open&absender=stadtwerke&bis=2024-12-31"
    r = client.post("/invoices-bulk", data={"op": "paid", "when": "due", "id": ids, "back": back})
    assert "3 Rechnungen als bezahlt markiert" in r.text and "vorgemerkt" in r.text
    with session_scope() as s:
        jan = s.get(Document, 830)
        assert jan.invoice.status == "paid" and jan.invoice.paid_on == date(2024, 1, 20) and jan.writeback_pending
        bar = s.query(Invoice).filter_by(issuer="Stadtwerke Bar").one()
        assert bar.status == "paid" and bar.paid_on == date(2024, 3, 1)  # ohne Fälligkeit: Rechnungsdatum
        assert s.get(Document, 832).invoice.status == "open" and s.get(Document, 833).invoice.status == "open"
    r = client.post("/invoices-bulk", data={"op": "paid", "when": "today", "id": ids, "back": back})
    assert "0 Rechnungen" in r.text  # schon bezahlt
    r = client.post("/invoices-bulk", data={"op": "open", "id": ids[:1], "back": back})
    assert "1 Rechnung wieder offen" in r.text
    r = client.post("/invoices-bulk", data={"op": "paid", "when": "date", "paid_date": "", "id": ids[:1], "back": back})
    assert "Bitte ein Datum wählen" in r.text
    client.post("/invoices-bulk", data={"op": "paid", "when": "date", "paid_date": "2024-06-30", "id": ids[:1], "back": back})
    with session_scope() as s:
        assert s.get(Invoice, ids[0]).paid_on == date(2024, 6, 30)


CONTRACT_FIELDS = {"key", "art", "name", "anbieter", "vertragsnr", "empfaenger", "status", "betrag", "intervall_monate",
                   "monatlich", "naechste_zahlung", "kuendigen_bis", "laufzeit_ende", "endet", "jederzeit_kuendbar",
                   "ohne_dokument", "link"}


def test_api_contracts(client, settings):
    from dateutil.relativedelta import relativedelta

    from app import recurring

    assert client.get("/api/vertraege").status_code == 403
    assert client.get("/api/vertraege", headers={"Authorization": "Bearer falsch"}).status_code == 403
    start = TODAY - relativedelta(months=5)
    txs = [Transaction(journal_id=f"kv{i}", group_id=f"gkv{i}", date=start + relativedelta(months=i), amount=48.2,
                       counterparty="Musterversicherung AG", iban=None, description="Beitrag", text="") for i in range(6)]
    with session_scope() as s:
        kfz_doc = Document(id=840, title="Kfz-Police", kind="contract", tags=[], review_state="confirmed")
        kfz_doc.contract = Contract(name="Kfz-Versicherung", provider="Musterversicherung AG", contract_number="KV-0815",
                                    start_date=TODAY - relativedelta(months=6), initial_term_months=12, renewal_mode="renews",
                                    renewal_months=12, notice_value=1, notice_unit="months", notice_to="term_end",
                                    status="active")
        kfz_doc.contract.set_payment(48.2, 1)
        s.add(kfz_doc)
        s.add(Contract(name="Streaming", provider="Flimmer", payee="Flimmer Media", monthly_cost=12.99,
                       renewal_mode="indefinite", notice_value=1, notice_unit="months", notice_to="any", status="active"))
        s.add(Contract(name="Zeitung", provider="Verlag", payment_amount=120.0, payment_interval=12, monthly_cost=10.0,
                       status="cancelled", cancelled_on=TODAY - timedelta(days=20), cancel_effective=TODAY + timedelta(days=40)))
        s.add(Contract(name="Altes Fitnessstudio", provider="Gym", status="cancelled", cancel_effective=TODAY - timedelta(days=5)))
        s.add(Contract(name="Beendeter Vertrag", provider="X", status="ended"))
        est = Contract(name="ESt-Vorauszahlung", provider="Finanzamt", category="notice", status="active")
        s.add(est)
        s.flush()
        bescheid = Document(id=841, title="Steuerbescheid", kind="notice", tags=[], review_state="confirmed")
        bescheid.notice = Notice(contract_id=est.id, authority="Finanzamt Musterstadt", prepayment_amount=850.0,
                                 prepayment_interval=3, prepayment_from=TODAY + timedelta(days=10), notice_date=TODAY)
        s.add(bescheid)
        recurring.run(s, txs)
        recurring.link_contract(s, recurring.stored(s)[0].key, kfz_doc.contract.id)
        kfz_id = kfz_doc.contract.id
    data = client.get("/api/vertraege?token=geheim").json()
    assert data["version"] == 1 and data["stand"][:10] == TODAY.isoformat()
    items = data["vertraege"]
    assert all(set(i) == CONTRACT_FIELDS for i in items)
    by = {i["name"]: i for i in items}
    assert list(by) == ["ESt-Vorauszahlung", "Kfz-Versicherung", "Streaming", "Zeitung"]  # sortiert, ohne Beendete
    kfz = by["Kfz-Versicherung"]
    assert kfz == {**kfz, "key": f"contract:{kfz_id}", "art": "vertrag", "anbieter": "Musterversicherung AG",
                   "vertragsnr": "KV-0815", "empfaenger": "Musterversicherung AG", "status": "active", "betrag": 48.2,
                   "intervall_monate": 1, "monatlich": 48.2, "endet": None, "jederzeit_kuendbar": False,
                   "ohne_dokument": False, "link": "/documents/840"}
    assert kfz["naechste_zahlung"] == (start + relativedelta(months=6)).isoformat()  # aus der zugeordneten Serie
    term_end = TODAY - relativedelta(months=6) + relativedelta(months=12) - timedelta(days=1)  # Tag vor dem Jahrestag
    assert kfz["kuendigen_bis"] < kfz["laufzeit_ende"] == term_end.isoformat()
    abo = by["Streaming"]
    assert abo["art"] == "abo" and abo["empfaenger"] == "Flimmer Media" and abo["betrag"] == 12.99
    assert abo["intervall_monate"] == 1 and abo["ohne_dokument"] and abo["link"].startswith("/contracts/")
    assert abo["jederzeit_kuendbar"] is True
    zeitung = by["Zeitung"]
    assert zeitung["status"] == "cancelled" and zeitung["endet"] == (TODAY + timedelta(days=40)).isoformat()
    assert zeitung["kuendigen_bis"] is None and zeitung["betrag"] == 120.0 and zeitung["intervall_monate"] == 12
    assert zeitung["monatlich"] == 10.0
    est_item = by["ESt-Vorauszahlung"]
    assert est_item["art"] == "bescheid" and est_item["betrag"] == 850.0 and est_item["intervall_monate"] == 3
    assert est_item["monatlich"] == 283.33 and est_item["naechste_zahlung"] == (TODAY + timedelta(days=10)).isoformat()
    assert est_item["kuendigen_bis"] is None and est_item["empfaenger"] == "Finanzamt"
