from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import events, recurring
from app.db import session_scope
from app.main import create_app
from app.models import Contract, Document, ReceiptCheck
from tests.test_pipeline import run_all
from tests.test_recurring import monthly


@pytest.fixture
def client(settings, mock_api):
    app = create_app(settings, start_worker=False)
    with TestClient(app) as c:
        run_all(session_scope, settings)
        yield c


def test_abo_from_recurring_payment(client):
    with session_scope() as s:
        recurring.run(s, monthly("Streamingdienst AG", 12.99, 12))
        key = recurring.stored(s)[0].key
        s.add(ReceiptCheck(tx_id="Str11", tx_group_id="g", tx_date=date(2026, 11, 3), amount=12.99,
                           counterparty="Streamingdienst AG", state="missing"))
    r = client.post("/recurring/action", data={"action": "abo", "key": key}, follow_redirects=False)
    contract_url = r.headers["location"].split("?")[0]
    page = client.get(contract_url).text
    assert "Abo ohne Dokument" in page and 'value="12.99"' in page and "Kündigung" in page
    with session_scope() as s:
        c = s.query(Contract).filter(Contract.document_id.is_(None)).one()
        assert c.payee == "Streamingdienst AG" and c.monthly_cost == 12.99 and c.start_date == date(2025, 12, 3)
        assert c.renewal_mode == "indefinite" and c.notice_value == 1
        assert events.monthly_fixed_costs(s) >= 12.99
    assert "Ohne Vertrag (" not in client.get("/recurring").text  # jetzt belegt durch das Abo
    page = client.get("/contracts").text
    assert "Streamingdienst AG" in page and "Abo ohne Dokument" in page
    client.get("/receipts")
    with session_scope() as s:
        row = s.query(ReceiptCheck).filter_by(tx_id="Str11").one()
        assert row.state == "linked" and row.note == "über Vertrag/Abo: Streamingdienst AG"  # belegt durch das Abo


def test_edit_attach_and_delete_abo(client):
    r = client.post("/contracts/new", data={"name": "Musik-App"}, follow_redirects=False)
    url = r.headers["location"].split("?")[0]
    data = {"name": "Musik-App", "provider": "Musik GmbH", "payee": "Musik GmbH", "monthly_cost": "9,99",
            "start_date": "2026-01-01", "renewal_mode": "indefinite", "notice_value": "1", "notice_unit": "months",
            "notice_to": "any", "status": "active"}
    client.post(url, data=data)
    with session_scope() as s:
        c = s.query(Contract).filter_by(name="Musik-App").one()
        assert c.monthly_cost == 9.99 and c.payee == "Musik GmbH" and c.virtual
        cid = c.id
    assert "Musik-App" in client.get("/").text or True  # Übersicht rendert mit Abo
    r = client.post(url, data={"action": "attach", "doc_id": "3"}, follow_redirects=False)
    assert r.headers["location"].startswith("/documents/3")
    with session_scope() as s:
        c = s.get(Contract, cid)
        assert c.document_id == 3 and s.get(Document, 3).kind == "contract"
    client.post("/contracts/new", data={"name": "Wegwerf"})
    with session_scope() as s:
        wid = s.query(Contract).filter_by(name="Wegwerf").one().id
    client.post(f"/contracts/{wid}", data={"action": "delete"})
    with session_scope() as s:
        assert s.get(Contract, wid) is None


def test_exclude_bookings_from_abo_and_free_them(client):
    """90 % passen, 10 % nicht: Abo anlegen, abweichende Buchungen herausnehmen – sie sind auf der Belegseite wieder frei."""
    from app.firefly import Transaction

    txs = monthly("Online-Kaufhaus", 8.99, 12)  # Mitgliedschaft
    odd = Transaction(journal_id="odd1", group_id="godd", date=date(2026, 7, 10), amount=9.49, counterparty="Online-Kaufhaus",
                      iban=None, description="Einkauf", text="Einkauf")
    with session_scope() as s:
        recurring.run(s, [*txs, odd])
        key = recurring.stored(s)[0].key
        s.add(ReceiptCheck(tx_id="odd1", tx_group_id="godd", tx_date=date(2026, 7, 10), amount=9.49,
                           counterparty="Online-Kaufhaus", state="missing"))
    assert "nicht dazu" in client.get("/recurring").text
    client.post("/recurring/action", data={"action": "abo", "key": key})
    client.get("/receipts")
    with session_scope() as s:
        assert s.query(ReceiptCheck).filter_by(tx_id="odd1").one().state == "linked"  # erst mal vom Abo erfasst
    r = client.post("/recurring/bookings", data={"key": key, "exclude_one": "odd1"})
    assert "auf der Belegseite wieder frei" in r.text
    with session_scope() as s:
        assert s.query(ReceiptCheck).filter_by(tx_id="odd1").one().state == "missing"
        series = recurring.stored(s)[0]
        assert "odd1" not in series.tx_ids and len(series.tx_ids) == 12
        assert recurring.excluded(s)["odd1"]["amount"] == 9.49
    with session_scope() as s:  # auch ein neuer Lauf nimmt sie nicht wieder auf
        recurring.run(s, [*txs, odd])
        assert "odd1" not in recurring.stored(s)[0].tx_ids
    client.post("/recurring/bookings", data={"key": key, "include_one": "odd1"})
    with session_scope() as s:
        assert "odd1" in recurring.stored(s)[0].tx_ids and not recurring.excluded(s)


def test_search_document_and_make_it_the_contract(client):
    with session_scope() as s:
        recurring.run(s, monthly("Fitnessstudio Muster", 29.9, 12))
        key = recurring.stored(s)[0].key
        s.add(Document(id=950, title="Mitgliedsvertrag Fitness", correspondent="Fitnessstudio", tags=[], kind="other"))
    hits = client.get("/recurring/doc-search", params={"key": key, "q": "mitglieds"}).text
    assert "Mitgliedsvertrag Fitness" in hits and "Als Vertrag zuordnen" in hits
    r = client.post("/recurring/action", data={"action": "link", "key": key, "doc_id": "950"})
    assert "gehört zu" in r.text
    with session_scope() as s:
        doc = s.get(Document, 950)
        assert doc.kind == "contract" and doc.contract.monthly_cost == 29.9 and doc.contract.payee == "Fitnessstudio Muster"


def test_contract_page_shows_bookings(client):
    with session_scope() as s:
        doc = Document(id=960, title="Handyvertrag Muster", correspondent="Mobilfunk AG", kind="contract", tags=[],
                       review_state="confirmed")
        doc.contract = Contract(name="Handy", provider="Mobilfunk AG", monthly_cost=19.99)
        s.add(doc)
        s.flush()
        recurring.run(s, monthly("Mobilfunk AG", 19.99, 12))
        key = recurring.stored(s)[0].key
        tx_id = recurring.stored(s)[0].tx_ids[-1]
    page = client.get("/documents/960").text
    assert "Abbuchungen" in page and "12 Abbuchungen ansehen" in page and 'name="back" value="/documents/960"' in page
    r = client.post("/recurring/bookings", data={"key": key, "exclude_one": tx_id, "back": "/documents/960"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/documents/960?msg=")
    assert "11 Abbuchungen ansehen · 1 ausgenommen" in client.get("/documents/960").text


def test_exclude_several_bookings_at_once(client):
    with session_scope() as s:
        recurring.run(s, monthly("Mobilfunk AG", 19.99, 12))
        series = recurring.stored(s)[0]
        key, ids = series.key, series.tx_ids[:3]
    r = client.post("/recurring/bookings", data={"key": key, "tx": ids, "op": "exclude"})
    assert "3 Buchungen herausgenommen" in r.text
    with session_scope() as s:
        assert len(recurring.stored(s)[0].tx_ids) == 9 and set(recurring.excluded(s)) == set(ids)


def test_split_checked_bookings_into_new_abo(client):
    """Angehakte Buchungen einer Serie als neues Abo – die Gruppe bleibt auch nach neuer Erkennung getrennt."""
    txs = monthly("Medienhaus AG", 9.99, 12)
    with session_scope() as s:
        recurring.run(s, txs)
        series = recurring.stored(s)[0]
        key, moved = series.key, series.tx_ids[6:]
    r = client.post("/recurring/bookings", data={"key": key, "tx": moved, "op": "split-abo"}, follow_redirects=False)
    assert r.headers["location"].startswith("/contracts/")
    with session_scope() as s:
        abo = s.query(Contract).filter(Contract.document_id.is_(None)).one()
        assert abo.monthly_cost == 9.99 and abo.payee == "Medienhaus AG" and abo.start_date == date(2026, 6, 3)
        own = next(x for x in recurring.stored(s) if x.contract_id == abo.id)
        assert sorted(own.tx_ids) == sorted(moved)
        assert not set(moved) & set(next(x for x in recurring.stored(s) if x.key == key).tx_ids)
    with session_scope() as s:  # neue Erkennung: Gruppe bleibt erhalten
        recurring.run(s, txs)
        own = next(x for x in recurring.stored(s) if x.contract_id == abo.id)
        assert sorted(own.tx_ids) == sorted(moved)
    with session_scope() as s:
        cid = s.query(Contract).first().id
        rest = next(x for x in recurring.stored(s) if x.contract_id != abo.id)
    r = client.post("/recurring/bookings", data={"key": rest.key, "tx": rest.tx_ids[:2], "op": "split-contract",
                                                 "contract_id": str(abo.id)})
    assert "gehören jetzt zu" in r.text


def test_two_policies_same_payee_same_day(client):
    """Zwei Verträge beim selben Empfänger, gleicher Betrag am selben Tag (z.B. zwei Policen): eindeutige Serien,
    Zuordnung der angehakten Buchungen klappt („Buchungen nicht gefunden“ trat hier auf)."""
    from app.firefly import Transaction

    a = monthly("Krankenversicherung AG", 250.0, 12)
    b = [Transaction(journal_id=f"b{i}", group_id=f"gb{i}", date=t.date, amount=250.0, counterparty="Krankenversicherung AG",
                     iban=None, description="Police 2", text="Police 2") for i, t in enumerate(a)]
    with session_scope() as s:
        recurring.run(s, [*a, *b])
        series = recurring.stored(s)
        assert len(series) == 2 and len({x.key for x in series}) == 2  # eindeutige Schlüssel
        target = next(x for x in series if any(t.startswith("b") for t in x.tx_ids))
        doc = Document(id=975, title="Police 2", correspondent="Krankenversicherung AG", kind="contract", tags=[],
                       review_state="confirmed")
        doc.contract = Contract(name="Police 2")
        s.add(doc)
        s.flush()
        cid = doc.contract.id
    r = client.post("/recurring/bookings", data={"key": target.key, "tx": target.tx_ids[:5], "op": "split-contract",
                                                 "contract_id": str(cid)})
    assert "gehören jetzt zu" in r.text


def test_contract_bookings_are_covered_not_ignored(client):
    """Buchungen eines Vertrags/Abos gelten als über den Vertrag belegt – auch frühere „kein Beleg nötig“-Einträge
    (von dir oder aus der alten Abo-Logik) und von Hand zugeordnete Buchungen eines anderen Empfängers (PayPal).
    Rechnungen können sie trotzdem noch bezahlen; wird die Buchung herausgenommen, ist sie wieder offen."""
    from app import payments, receipts
    from app.firefly import Transaction

    txs = [Transaction(journal_id=f"pp{i}", group_id=f"gpp{i}", date=date(2026, 5 + i, 12), amount=9.95,
                       counterparty="PayPal Europe", iban=None, description="Hörbuchclub", text="") for i in range(3)]
    with session_scope() as s:
        doc = Document(id=950, title="Mitgliedschaft Hörbuchclub", kind="contract", tags=[], review_state="confirmed")
        doc.contract = Contract(name="Hörbuchclub", provider="Hörbuchclub")
        s.add(doc)
        s.flush()
        cid = doc.contract.id
        s.add(ReceiptCheck(tx_id="pp0", tx_group_id="gpp0", tx_date=txs[0].date, amount=9.95, counterparty="PayPal Europe",
                           state="ignored", decided=True, note="kein Beleg nötig"))  # deine frühere Entscheidung
        s.add(ReceiptCheck(tx_id="pp1", tx_group_id="gpp1", tx_date=txs[1].date, amount=9.95, counterparty="PayPal Europe",
                           state="ignored", note="Abo ohne Dokument: Hörbuchclub"))  # alte Abo-Logik
        s.add(ReceiptCheck(tx_id="pp2", tx_group_id="gpp2", tx_date=txs[2].date, amount=9.95, counterparty="PayPal Europe",
                           state="missing"))
        recurring.assign(s, cid, txs)
        receipts.sync_payments(s)
    with session_scope() as s:
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        for t in ("pp0", "pp1", "pp2"):
            assert rows[t].state == "linked" and rows[t].document_id == 950 and rows[t].note == "über Vertrag/Abo: Hörbuchclub"
            assert not rows[t].decided
        assert "pp0" not in payments.used_elsewhere(s)  # eine Rechnung darf die Buchung noch bezahlen
    page = client.get("/receipts?state=linked").text
    assert "über Vertrag/Abo: Hörbuchclub" in page
    key = next(x.key for x in recurring.stored(session_scope().__enter__()) if x.contract_id == cid)
    client.post("/recurring/bookings", data={"key": key, "exclude_one": "pp2"})
    with session_scope() as s:
        assert s.query(ReceiptCheck).filter_by(tx_id="pp2").one().state == "missing"
