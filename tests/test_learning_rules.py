import httpx
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import learning, receipts, rules
from app.db import session_scope
from app.extraction.rules import field
from app.main import create_app
from app.models import Document, Invoice, MetaDecision, PaymentMatch, ReceiptCheck, RuleProposal
from tests.conftest import PAPERLESS
from tests.test_payments import FIREFLY, tx
from tests.test_pipeline import run_all


def confirmed_invoice(s, doc_id, corr, invoice_date, due_date, method="transfer", iban="DE02120300000000202051", amount=50.0):
    doc = Document(id=doc_id, title=f"Rechnung {doc_id}", correspondent=corr, kind="invoice", kind_source="doctype",
                   review_state="confirmed", extraction_state="done", suggestions={}, tags=[])
    doc.invoice = Invoice(amount=amount, invoice_date=invoice_date, due_date=due_date, payment_method=method, iban=iban,
                          status="open", issuer=corr)
    s.add(doc)
    return doc


# --------------------------------------------------------------------------- 5: Felder lernen


def test_profiles_and_apply(db):
    with db() as s:
        confirmed_invoice(s, 101, "Versorger", date(2026, 1, 1), date(2026, 1, 15))
        confirmed_invoice(s, 102, "Versorger", date(2026, 2, 1), date(2026, 2, 15))
        confirmed_invoice(s, 103, "Versorger", date(2026, 3, 1), date(2026, 3, 16))
        confirmed_invoice(s, 104, "Einmalig", date(2026, 3, 1), date(2026, 3, 16))  # nur eine -> nichts gelernt
    with db() as s:
        p = learning.profiles(s)
        assert list(p) == ["Versorger"]
        assert p["Versorger"]["fields"]["due_days"]["value"] == 14
        assert p["Versorger"]["fields"]["payment_method"]["value"] == "transfer"
        doc = Document(id=200, title="Neue Rechnung", correspondent="Versorger", tags=[])
        sugg = {"invoice_date": field(date(2026, 4, 1), 0.9), "payment_method": field("transfer", 0.5, "default")}
        filled = learning.apply(s, doc, "invoice", sugg, 0.8)
        assert set(filled) == {"payment_method", "iban", "due_date"}
        assert sugg["due_date"] == {"value": "2026-04-15", "confidence": 0.85, "source": "learned"}
        # Abschalten wirkt sofort
        learning.set_disabled(s, "Versorger", "iban", True)
        sugg = {"invoice_date": field(date(2026, 4, 1), 0.9)}
        assert "iban" not in learning.apply(s, doc, "invoice", sugg, 0.8)
        # Sichere Regel-Treffer werden nicht überschrieben
        sugg = {"invoice_date": field(date(2026, 4, 1), 0.9), "due_date": field(date(2026, 4, 30), 0.9)}
        learning.apply(s, doc, "invoice", sugg, 0.8)
        assert sugg["due_date"]["value"] == "2026-04-30"


@pytest.fixture
def client(settings, mock_api):
    settings.firefly_url, settings.firefly_token = FIREFLY, "t"
    app = create_app(settings, start_worker=False)
    with TestClient(app) as c:
        run_all(session_scope, settings)
        yield c


def test_accuracy_counted_on_first_confirmation(client):
    with session_scope() as s:
        doc = s.get(Document, 3)
        doc.review_state = "pending"
        sugg = doc.suggestions
    form = {k: v["value"] for k, v in sugg.items() if not k.startswith("_") and v.get("value") is not None}
    form["amount"] = "1,00"  # Regel lag beim Betrag falsch
    client.post("/documents/3/confirm", data=form)
    with session_scope() as s:
        rows = {(r["source"], r["field"]): r for r in learning.accuracy(s)}
    assert rows[("rule", "amount")]["correct"] == 0 and rows[("rule", "amount")]["total"] == 1
    assert rows[("rule", "due_date")]["rate"] == 100
    page = client.get("/rules").text
    assert "Wie gut ist die Erkennung?" in page and "0 von 1" in page


# --------------------------------------------------------------------------- 1: Belege


def test_receipt_check_states(db, settings):
    settings.receipts_min_amount = 20
    with db() as s:
        inv_doc = confirmed_invoice(s, 101, "Elektromarkt", date(2026, 9, 1), date(2026, 9, 15), amount=249.9)
        s.add(Document(id=102, title="Kassenbon Baumarkt", correspondent="Baumarkt Müller", created=date(2026, 9, 9), tags=[]))
    transactions = [
        tx("1", date(2026, 9, 10), 249.9, "Elektromarkt GmbH", "Kauf"),  # Rechnung mit gleichem Betrag
        tx("2", date(2026, 9, 10), 87.5, "Baumarkt Müller", "Einkauf"),  # Dokument desselben Absenders in der Nähe
        tx("3", date(2026, 9, 11), 120.0, "Unbekannt AG", "Lastschrift"),  # nichts
        tx("4", date(2026, 9, 12), 12.0, "Kiosk", ""),  # unter Mindestbetrag
        tx("5", date(2026, 9, 12), 60.0, "Supermarkt Nord", ""),
    ]
    with db() as s:
        receipts.set_ignored_counterparties(s, ["supermarkt"])
    with db() as s:
        counts = receipts.check(s, transactions, settings)
        assert counts["checked"] == 4 and counts["missing"] == 1 and counts["candidate"] == 2
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert rows["1"].candidates[0]["id"] == 101 and "gleicher Betrag" in rows["1"].candidates[0]["reason"]
        assert rows["2"].candidates[0]["id"] == 102 and rows["5"].state == "ignored"
        assert receipts.link(s, rows["3"], 102)
    with db() as s:
        receipts.check(s, transactions, settings)  # deine Entscheidung bleibt
        assert s.query(ReceiptCheck).filter_by(tx_id="3").one().state == "linked"


def test_receipts_page_and_actions(client, mock_api):
    from tests.test_payments import FIREFLY_PAGE

    mock_api.get(f"{FIREFLY}/api/v1/transactions").respond(json=FIREFLY_PAGE)
    client.post("/receipts/run")
    page = client.get("/receipts").text
    assert "Stadtwerke" in page and "78,00 €" in page and "Buchung prüfen" in page and "Vorschlag prüfen" in page
    with session_scope() as s:
        row = s.query(ReceiptCheck).one()
        assert row.state == "candidate" and row.candidates[0]["id"] == 1
    client.post(f"/receipts/{row.id}/link", data={"doc_id": "1"})
    assert "zugeordnet" in client.get("/receipts?state=linked").text
    client.post(f"/receipts/{row.id}/reopen")
    client.post(f"/receipts/{row.id}/ignore-counterparty")
    page = client.get("/receipts?state=ignored").text
    assert "Ausgeblendete Empfänger (1)" in page and "Empfänger ausgeblendet" in page


# --------------------------------------------------------------------------- 6: Regelvorschläge


def add_docs(s, corr, n, tags, doctype="Rechnung", start=300):
    for i in range(n):
        s.add(Document(id=start + i, title=f"{corr} {i}", correspondent=corr, document_type=doctype,
                       tags=list(tags), extraction_state="skipped"))


def test_rule_proposals_and_preview(db):
    with db() as s:
        add_docs(s, "Stadtwerke Nord", 9, ["Strom", "Haus", "2024"])
        s.add(Document(id=399, title="Abschlag ohne Tags", correspondent="Stadtwerke Nord", document_type="Brief", tags=["Strom"],
                       meta_accepted={"tag:Haus": {"value": "Haus", "source": "llm"}}, extraction_state="skipped"))
        add_docs(s, "Wenige", 3, ["X"], start=500)  # zu wenige Dokumente
    with db() as s:
        found = rules.compute(s)
        assert "Stadtwerke Nord" in found and "Wenige" not in found
        # Jahres-Tag wird nie vorgeschlagen; vorgemerktes „Haus“ zählt mit
        assert set(found["Stadtwerke Nord"]["tags"]) == {"Strom", "Haus"}
        assert found["Stadtwerke Nord"]["document_type"] == {"Rechnung": 9}
        assert rules.refresh(s) >= 1
    with db() as s:
        p = s.query(RuleProposal).filter_by(correspondent="Stadtwerke Nord").one()
        pv = rules.preview(s, p)
        assert pv["total"] == 10 and pv["unchanged"] == 9 and pv["conflicts"][0]["id"] == 399  # Typ Brief -> Rechnung
        # Verworfener Tag wird nicht (mehr) vorgeschlagen
        s.add(MetaDecision(document_id=300, key="tag:Haus", item="tag", correspondent="Stadtwerke Nord", value="Haus",
                           source="llm", decision="dismissed"))
    with db() as s:
        rules.refresh(s)
        assert s.query(RuleProposal).filter_by(correspondent="Stadtwerke Nord").one().tags == ["Strom"]


def test_rules_page_edit_approve(client, mock_api):
    with session_scope() as s:
        add_docs(s, "Stadtwerke", 6, ["Haus"], start=300)
    page = client.get("/rules").text
    assert "Wenn Korrespondent = „Stadtwerke“" in page and "passende Dokumente" in page
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one().id
    client.post(f"/rules/proposals/{pid}", data={"action": "save", "tag": ["Haus", "Steuer"], "document_type": "Rechnung"})
    with session_scope() as s:
        p = s.get(RuleProposal, pid)
        assert p.tags == ["Haus", "Steuer"] and p.edited
    client.post(f"/rules/proposals/{pid}", data={"action": "approved"})
    page = client.get("/rules").text
    assert "So legst du die Regel in Paperless an" in page and "Hat Korrespondent" in page
    assert '"assign_tags": [' in page and '"filter_has_correspondent": 10' in page
    # Der Companion hat nichts nach Paperless geschrieben
    assert not [c for c in mock_api.calls if c.request.method in ("POST", "PATCH", "PUT", "DELETE")
                and "paperless" in str(c.request.url)]
    client.post(f"/rules/proposals/{pid}", data={"action": "created"})
    assert "In Paperless angelegt (1)" in client.get("/rules?show=created").text


def test_api_payload_shape():
    p = RuleProposal(correspondent="Stadtwerke", tags=["Haus", "Unbekannt"], document_type="Rechnung")
    ids = {"correspondents": {"stadtwerke": 10}, "tags": {"haus": 31}, "document_types": {"rechnung": 20}}
    assert rules.api_payload(p, ids) == {
        "name": "Companion: Stadtwerke", "order": 100, "enabled": True,
        "triggers": [{"type": 2, "filter_has_correspondent": 10}],
        "actions": [{"type": 1, "assign_tags": [31], "assign_document_type": 20}],
    }


def test_analysis_uses_learned_fields(db, settings, mock_api):
    from app import pipeline
    from app.paperless import PaperlessClient
    from tests.conftest import PAPERLESS

    with db() as s:
        confirmed_invoice(s, 101, "Stadtwerke", date(2026, 1, 5), date(2026, 1, 19), method="debit", iban=None)
        confirmed_invoice(s, 102, "Stadtwerke", date(2026, 2, 5), date(2026, 2, 19), method="debit", iban=None)
    run_all(db, settings)
    with db() as s:
        doc = s.get(Document, 1)  # Stromrechnung der Stadtwerke
        assert doc.suggestions["payment_method"] == {"value": "debit", "confidence": 0.85, "source": "learned"}
        info = pipeline.process_document(s, doc, PaperlessClient(PAPERLESS, "x"), None, settings)
        assert info["learned"] == ["payment_method"] and "payment_method" not in info["wanted"]


def test_auto_confirmed_invoices_are_not_learned_from(db):
    with db() as s:
        confirmed_invoice(s, 101, "Versorger", date(2026, 1, 1), date(2026, 1, 15), method="debit")
        confirmed_invoice(s, 102, "Versorger", date(2026, 2, 1), date(2026, 2, 15), method="debit")
        auto = confirmed_invoice(s, 103, "Versorger", date(2026, 3, 1), date(2026, 3, 15), method="transfer")
        auto.auto_confirmed = True
    with db() as s:
        assert learning.profiles(s)["Versorger"]["fields"]["payment_method"] == {
            "value": "debit", "basis": "2 von 2", "disabled": False}


def test_keyword_and_doctype_rules_with_outliers(db):
    with db() as s:
        # 6 Versicherungs-Dokumente verschiedener Absender, eines ohne Tag -> Ausreißer
        for i in range(6):
            s.add(Document(id=600 + i, title=f"Versicherung Beitrag {i}", correspondent=f"Versicherer {i % 3}",
                           tags=["Versicherung"] if i else [], extraction_state="skipped"))
        # Dokumenttyp -> Tag
        for i in range(6):
            s.add(Document(id=700 + i, title=f"Abrechnung {i}", correspondent=f"Firma {i}", document_type="Lohnabrechnung",
                           tags=["Gehalt"], extraction_state="skipped"))
    with db() as s:
        found = rules.compute(s)
        # 5 von 6 = 83 % < 85 % -> noch kein Stichwort-Vorschlag; mit einem weiteren Dokument schon
        assert "wort:versicherung" not in found and found["typ:Lohnabrechnung"]["tags"] == {"Gehalt": 6}
        s.add(Document(id=606, title="Versicherung Police", correspondent="Versicherer 9", tags=["Versicherung"],
                       extraction_state="skipped"))
        for i in range(607, 612):
            s.add(Document(id=i, title=f"Versicherung Nachtrag {i}", correspondent=f"V{i}", tags=["Versicherung"],
                           extraction_state="skipped"))
    with db() as s:
        rules.refresh(s)
        p = s.query(RuleProposal).filter_by(correspondent="wort:versicherung").one()
        assert p.trigger == "keyword" and p.tags == ["Versicherung"] and rules.label(p) == "Wenn Stichwort im Titel enthält „versicherung“"
        pv = rules.preview(s, p)
        assert [e["id"] for e in pv["changed"]] == [600]
        # Ausreißer zum Korrigieren vormerken – nur im Companion
        assert rules.prefill_fixes(s, p, [600]) == 1
    with db() as s:
        doc = s.get(Document, 600)
        assert doc.meta_accepted["tag:Versicherung"]["source"] == "rule" and doc.meta_pending and doc.tags == []
        assert rules.preview(s, s.query(RuleProposal).filter_by(correspondent="wort:versicherung").one())["changed"] == []
        ids = {"tags": {"versicherung": 5}, "document_types": {}, "correspondents": {}}
        objects = {"tags": {"versicherung": {"match": "police", "matching_algorithm": 1}}}
        payload = rules.api_payload(s.query(RuleProposal).filter_by(correspondent="wort:versicherung").one(), ids, objects)
        assert payload == [{"PATCH": "/api/tags/5/", "match": "police versicherung", "matching_algorithm": 1}]


def test_similar_names(db):
    with db() as s:
        s.add(Document(id=1, title="a", correspondent="Telekom", tags=["Kfz"], extraction_state="skipped"))
        s.add(Document(id=2, title="b", correspondent="Telekom Deutschland GmbH", tags=["KFZ"], extraction_state="skipped"))
        s.add(Document(id=3, title="c", correspondent="Stadtwerke", tags=["Rechnungen", "Rechnung"], extraction_state="skipped"))
    with db() as s:
        sim = rules.similar_names(s)
        assert [n for n, _ in sim["Korrespondenten"][0]] == ["Telekom", "Telekom Deutschland GmbH"] or \
            sorted(n for n, _ in sim["Korrespondenten"][0]) == ["Telekom", "Telekom Deutschland GmbH"]
        tag_groups = [sorted(n for n, _ in g) for g in sim["Tags"]]
        assert ["KFZ", "Kfz"] in tag_groups and ["Rechnung", "Rechnungen"] in tag_groups


def test_rules_page_fix_outliers(client):
    with session_scope() as s:
        add_docs(s, "Stadtwerke", 10, ["Haus"], start=300)
        s.get(Document, 300).tags = []
    page = client.get("/rules?trigger=correspondent").text
    assert "abweichend" in page and "Ähnliche Namen" in page
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one().id
    response = client.post(f"/rules/proposals/{pid}", data={"action": "fix", "fix": ["300"], "back": "trigger=correspondent"},
                           follow_redirects=False)
    assert response.headers["location"].startswith("/rules?trigger=correspondent&msg=F%C3%BCr%201%20Dokumente")
    page = client.get("/paperless-changes").text
    assert "Vorgemerkt – wartet auf Übertragung" in page and "Regel</span>" in page


# --------------------------------------------------------------------------- Korrespondent aus Text

from app import identifiers  # noqa: E402

TEXT_SW = "Stadtwerke Musterstadt GmbH · www.stadtwerke-musterstadt.de · IBAN DE89 3704 0044 0532 0130 00 · Kundennummer: 4711-0815"
TEXT_OWN = "Mein Konto IBAN DE02120300000000202051"  # eigene IBAN steht bei vielen Absendern


def test_extract_identifiers():
    found = identifiers.extract(TEXT_SW + " USt-IdNr. DE 123 456 789 info@paypal.com")
    assert found["iban"] == ["DE89370400440532013000"] and found["vat"] == ["DE123456789"]
    assert found["domain"] == ["stadtwerke-musterstadt.de"] and found["number"] == ["4711-0815"]
    import re
    pattern = identifiers.regex_for("iban", "DE89370400440532013000")
    assert re.search(pattern, "IBAN: DE89 3704 0044 0532 0130 00") and re.search(pattern, "DE89370400440532013000")


def add_text_doc(s, doc_id, corr, text):
    doc = Document(id=doc_id, title=f"Brief {doc_id}", correspondent=corr, tags=[], extraction_state="skipped")
    identifiers.store(doc, text)
    s.add(doc)


def test_content_rule_and_outliers(db):
    with db() as s:
        for i in range(4):
            add_text_doc(s, 800 + i, "Stadtwerke", TEXT_SW + " " + TEXT_OWN if i % 2 else TEXT_SW)
        add_text_doc(s, 804, "Stadtwerke", "Ablesekarte ohne Merkmale")  # wird nicht erkannt
        for i in range(3):
            add_text_doc(s, 810 + i, "Versicherung", "Allianz " + TEXT_OWN + " www.allianz.de")
        add_text_doc(s, 820, None, "Rechnung " + TEXT_SW)  # ohne Korrespondent -> würde erkannt
        s.add(Document(id=821, title="noch nicht gelesen", tags=[], extraction_state="skipped"))
    with db() as s:
        found = rules.compute_text(rules.archive(s))
        rule = found["text:Stadtwerke"]
        # eigene IBAN kommt bei zwei Absendern vor -> nie ein Merkmal
        assert "iban:DE02120300000000202051" not in rule["terms"]
        assert list(rule["terms"])[0] == "iban:DE89370400440532013000" and rule["coverage"] == 4 and rule["docs"] == 5
        rules.refresh(s)
        p = s.query(RuleProposal).filter_by(correspondent="text:Stadtwerke").one()
        assert p.trigger == "content" and rules.label(p) == "Korrespondent „Stadtwerke“ am Text erkennen"
        pv = rules.preview(s, p)
        assert pv["unchanged"] == 4 and [e["id"] for e in pv["changed"]] == [820] and [e["id"] for e in pv["missed"]] == [804]
        assert rules.prefill_fixes(s, p, [820]) == 1
    with db() as s:
        doc = s.get(Document, 820)
        assert doc.meta_accepted["correspondent"] == {"value": "Stadtwerke", "source": "rule", "new_tag": False,
                                                      "at": doc.meta_accepted["correspondent"]["at"]}
        p = s.query(RuleProposal).filter_by(correspondent="text:Stadtwerke").one()
        payload = rules.api_payload(p, {"correspondents": {"stadtwerke": 10}, "tags": {}, "document_types": {}})
        assert payload["PATCH"] == "/api/correspondents/10/" and payload["matching_algorithm"] == 4
        assert payload["match"].startswith(r"DE89\s?3704")
        # Merkmale abwählen
        rules.update(p, [], None, ["domain:stadtwerke-musterstadt.de"])
        assert p.match_terms == ["domain:stadtwerke-musterstadt.de"] and p.edited


def test_identifier_scan_and_review_tag(db, settings, mock_api):
    from app.paperless import PaperlessClient
    from tests.conftest import PAPERLESS

    run_all(db, settings)
    with db() as s:
        assert identifiers.progress(s) == {"total": 3, "done": 3}  # beim Analysieren schon gelesen
        s.add(Document(id=50, title="Archiv", correspondent="Stadtwerke", tags=[], extraction_state="skipped"))
    with db() as s:
        assert identifiers.scan(s, PaperlessClient(PAPERLESS, "x"), limit=5) == 1
        assert identifiers.progress(s)["done"] == 4
    p = RuleProposal(correspondent="Stadtwerke", trigger="correspondent", condition="Stadtwerke", tags=["Haus"])
    ids = {"correspondents": {"stadtwerke": 10}, "tags": {"haus": 31, "zu prüfen": 99}, "document_types": {}}
    assert rules.api_payload(p, ids, review_tag="Zu prüfen")["actions"][0]["assign_tags"] == [31, 99]


def test_rules_page_groups_and_colors(client):
    with session_scope() as s:
        for i in range(3):
            add_text_doc(s, 900 + i, "Stadtwerke", TEXT_SW)
            s.get(Document, 900 + i).tags = ["Haus"]
        add_docs(s, "Stadtwerke", 30, ["Haus"], start=300)
    page = client.get("/rules").text
    assert '<h3 class="rule-group t-content">Korrespondent aus Text</h3>' in page
    assert page.index("t-content") < page.index('class="rule-group t-correspondent"')
    assert 'class="rule t-content"' in page and "Textmerkmale (IBAN, Domain, Kundennr.) gelesen" in page


def test_own_identifiers_are_never_used(db, mock_api):
    from app.firefly import FireflyClient

    mock_api.get(f"{FIREFLY}/api/v1/accounts").respond(json={"data": [
        {"attributes": {"iban": "DE02 1203 0000 0000 2020 51"}}, {"attributes": {"iban": None}}]})
    assert FireflyClient(FIREFLY, "t").own_ibans() == ["DE02120300000000202051"]
    with db() as s:
        for i in range(3):  # eigene IBAN nur bei einem Absender -> wäre sonst ein Merkmal
            add_text_doc(s, 960 + i, "Allianz", "Allianz " + TEXT_OWN)
    with db() as s:
        assert "text:Allianz" in rules.compute(s)
        identifiers.set_own_terms(s, identifiers.FIREFLY_OWN_KEY, ["iban:DE02120300000000202051"])
    with db() as s:
        assert "text:Allianz" not in rules.compute(s)


def test_mark_own_term_in_ui(client):
    with session_scope() as s:
        for i in range(3):
            add_text_doc(s, 960 + i, "Allianz", "Allianz www.allianz.de " + TEXT_OWN)
    client.get("/rules")
    client.post("/rules/own-term", data={"own_term": "iban:DE02120300000000202051"})
    with session_scope() as s:
        p = s.query(RuleProposal).filter_by(correspondent="text:Allianz").one()
        assert p.match_terms == ["domain:allianz.de"]
    page = client.get("/rules?trigger=content").text
    assert "Eigene Merkmale, die nie verwendet werden" in page and "IBAN DE02120300000000202051" in page
    client.post("/rules/own-term", data={"own_term": "iban:DE02120300000000202051", "undo": "1"})
    with session_scope() as s:
        assert "iban:DE02120300000000202051" not in identifiers.own_terms(s)


# --------------------------------------------------------------------------- Testbetrieb und bestehende Paperless-Regeln

from app import paperless_rules  # noqa: E402


def test_trial_after_approval(db):
    with db() as s:
        add_docs(s, "Stadtwerke", 6, ["Haus"], start=300)
    with db() as s:
        rules.refresh(s)
        p = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one()
        rules.set_state(p, "approved", s)
        assert p.baseline_doc_id == 305
        assert rules.trial(s, p, rules.archive(s)) == {"total": 0, "correct": 0, "open": 0, "wrong": []}
        # Neue Dokumente nach der Freigabe: eines richtig, eines falsch, eines noch offen
        s.add(Document(id=400, title="neu 1", correspondent="Stadtwerke", document_type="Rechnung", tags=["Haus"],
                       extraction_state="done"))
        s.add(Document(id=401, title="neu 2", correspondent="Stadtwerke", document_type="Rechnung", tags=["Strom"],
                       extraction_state="done"))
        s.add(Document(id=402, title="neu 3", correspondent="Stadtwerke", tags=[], extraction_state="queued"))
        s.add(Document(id=403, title="anderer", correspondent="Telekom", tags=[], extraction_state="done"))
    with db() as s:
        p = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one()
        tr = rules.trial(s, p, rules.archive(s))
        assert tr["total"] == 3 and tr["correct"] == 1 and tr["open"] == 1
        assert tr["wrong"] == [{"id": 401, "title": "neu 2", "problems": ["Tag Haus fehlt"]}]
        rules.set_state(p, "proposed", s)
        assert p.baseline_doc_id is None and rules.trial(s, p, rules.archive(s)) is None


def test_existing_paperless_rules_coverage():
    data = {
        "objects": {
            "tags": [{"id": 31, "name": "Haus", "matching_algorithm": 6}, {"id": 5, "name": "Versicherung", "matching_algorithm": 1,
                                                                            "match": "police versicherung"}],
            "correspondents": [{"id": 10, "name": "Stadtwerke", "matching_algorithm": 4, "match": r"DE89\s?3704\s?0044\s?0532\s?0130\s?00"}],
            "document_types": [{"id": 20, "name": "Rechnung", "matching_algorithm": 0}],
        },
        "workflows": [{"name": "Strom", "enabled": True, "triggers": [{"type": 2, "filter_has_correspondent": 10}],
                       "actions": [{"type": 1, "assign_tags": [31], "assign_document_type": 20}]}],
        "errors": [],
    }
    wf = paperless_rules.workflows(data)
    assert wf[0]["conditions"] == [("Korrespondent", "Stadtwerke")] and wf[0]["tags"] == ["Haus"] and wf[0]["document_type"] == "Rechnung"
    assert paperless_rules.matchings(data)[0]["algorithm_label"] == "automatisch (lernend)"
    covered = RuleProposal(correspondent="Stadtwerke", trigger="correspondent", condition="Stadtwerke", tags=["Haus"],
                           document_type="Rechnung")
    assert paperless_rules.coverage(covered, data)["state"] == "covered"
    partial = RuleProposal(correspondent="Stadtwerke", trigger="correspondent", condition="Stadtwerke", tags=["Haus", "Strom"])
    assert paperless_rules.coverage(partial, data)["state"] == "partial"
    conflict = RuleProposal(correspondent="Stadtwerke", trigger="correspondent", condition="Stadtwerke", tags=[], document_type="Brief")
    assert paperless_rules.coverage(conflict, data)["state"] == "conflict"
    text = RuleProposal(correspondent="text:Stadtwerke", trigger="content", condition="Stadtwerke",
                        match_terms=["iban:DE89370400440532013000"])
    assert paperless_rules.coverage(text, data)["state"] == "covered"
    kw = RuleProposal(correspondent="wort:versicherung", trigger="keyword", condition="versicherung", tags=["Versicherung"])
    assert paperless_rules.coverage(kw, data)["state"] == "covered"


def test_rules_page_auto_marks_created(client, mock_api):
    from tests.conftest import PAPERLESS, page

    mock_api.get(f"{PAPERLESS}/api/workflows/").respond(json=page([
        {"name": "Haus-Regel", "enabled": True, "triggers": [{"type": 2, "filter_has_correspondent": 10}],
         "actions": [{"type": 1, "assign_tags": [31], "assign_document_type": 20}]}]))
    with session_scope() as s:
        add_docs(s, "Stadtwerke", 30, ["Haus"], start=300)
    client.get("/rules")
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one().id
    response = client.post(f"/rules/proposals/{pid}", data={"action": "approved"})  # folgt der Weiterleitung
    assert "als angelegt markiert" in response.text and "Haus-Regel" in response.text
    with session_scope() as s:
        assert s.get(RuleProposal, pid).state == "created"


def test_own_term_via_rule_form_fallback(client):
    """Ignoriert ein Browser „formaction“, landet „gehört mir“ beim Regel-Formular – das muss trotzdem klappen."""
    with session_scope() as s:
        for i in range(3):
            add_text_doc(s, 960 + i, "Allianz", "Allianz www.allianz.de " + TEXT_OWN)
    page = client.get("/rules?trigger=content").text
    assert "gehört mir – ignorieren" in page and "eigen?" not in page
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="text:Allianz").one().id
    response = client.post(f"/rules/proposals/{pid}", data={"own_term": "iban:DE02120300000000202051",
                                                             "term": ["iban:DE02120300000000202051", "domain:allianz.de"]})
    assert response.status_code == 200 and "ist als eigenes Merkmal markiert" in response.text
    response = client.post(f"/rules/proposals/{pid}", data={})
    assert response.status_code == 200 and "Keine Aktion erkannt" in response.text


def test_rule_documents_page(client):
    with session_scope() as s:
        add_docs(s, "Stadtwerke", 30, ["Haus"], start=300)
        s.get(Document, 300).tags = []
        for i in range(3):
            add_text_doc(s, 900 + i, "Stadtwerke", TEXT_SW)
    client.get("/rules")
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one().id
        tid = s.query(RuleProposal).filter_by(correspondent="text:Stadtwerke").one().id
    page = client.get("/rules").text
    assert f'href="/rules/{pid}/docs?group=matched"' in page and "Alle Dokumente ansehen" in page
    page = client.get(f"/rules/{pid}/docs?group=matched").text
    assert "Schon passend (" in page and "Stadtwerke 1" in page and 'data-src="/documents/301/preview' in page
    head = page.split('class="rule-doc grp-matched"')[1].split("</summary>")[0]  # ohne Aufklappen sichtbar
    import re
    doc_id = re.search(r'src="/documents/(\d+)/preview', head).group(1)
    assert f'href="/documents/{doc_id}"' in head and f"/documents/{doc_id}/details" in head
    page = client.get(f"/rules/{pid}/docs?group=changed").text
    assert "Brief 900" in page and "Typ leer → Rechnung" in page
    page = client.get(f"/rules/{tid}/docs").text
    assert "Erkannt (3)" in page and "Nicht erkannt" in page
    assert client.get("/rules/9999/docs").status_code == 404


class FakeSearch:
    """Paperless-Volltextsuche: merkt sich die Anfragen und liefert vorgegebene Treffer."""

    def __init__(self, hits):
        self.hits, self.queries = hits, []

    def search(self, query, start=None, end=None, limit=10):
        self.queries.append((query, start, end))
        return self.hits.get(query, [])


def test_receipts_text_search_learning_and_fixed(db, settings):
    settings.receipts_min_amount = 20
    with db() as s:
        s.add(Document(id=201, title="Kassenbon Fahrrad", correspondent=None, created=date(2026, 9, 8), tags=[]))
        s.add(Document(id=202, title="Bestellung Kopfhörer", correspondent="Amazon", created=date(2026, 9, 20), tags=[]))
        s.add(Document(id=203, title="Bestellung Kabel", correspondent="Amazon", created=date(2026, 10, 2), tags=[]))
        s.add(Document(id=204, title="Mietvertrag", correspondent="Vermieter", created=date(2020, 1, 1), tags=[]))
    first = [tx("1", date(2026, 9, 10), 349.0, "Kartenzahlung 4711", "Zweirad"),  # nur über den Betrag im Text zu finden
             tx("2", date(2026, 9, 21), 59.99, "AMZN Mktp DE*2K4", ""),
             tx("3", date(2026, 9, 1), 900.0, "Vermieter Meier", "Miete September")]
    paperless = FakeSearch({'"349,00"': [{"id": 201, "title": "Kassenbon Fahrrad"}]})
    with db() as s:
        counts = receipts.check(s, first, settings, paperless)
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert counts["candidate"] == 1 and rows["1"].candidates == [
            {"id": 201, "title": "Kassenbon Fahrrad", "reason": "Betrag 349,00 € im Dokumenttext"}]
        assert paperless.queries[0] == ('"349,00"', date(2026, 7, 27), date(2026, 9, 20))
        assert rows["2"].state == "missing" and rows["2"].text_searched
        # du ordnest zu: Amazon-Buchung -> Amazon-Dokument, Miete -> Mietvertrag (künftig immer)
        assert receipts.link(s, rows["2"], 202) and receipts.link(s, rows["3"], 204)
        receipts.set_fixed(s, rows["3"].counterparty, 204)
        assert receipts.aliases(s)["amzn mktp"] == {"Amazon": 1}
    asked = len(paperless.queries)
    later = [*first, tx("4", date(2026, 10, 3), 12.49 + 20, "AMZN Mktp DE*9X1", ""),  # anderer Zusatz, gleicher Händler
             tx("5", date(2026, 10, 1), 900.0, "Vermieter Meier", "Miete Oktober")]
    with db() as s:
        receipts.check(s, later, settings, paperless)
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert rows["4"].state == "candidate" and rows["4"].candidates[0]["id"] == 203
        assert "früher so zugeordnet" in rows["4"].candidates[0]["reason"]
        assert rows["5"].state == "linked" and rows["5"].document_id == 204 and "Dauerauftrag" in rows["5"].note
        assert rows["1"].candidates[0]["id"] == 201  # Treffer der Textsuche bleibt, ohne erneut zu suchen
        assert len(paperless.queries) == asked
        hits = receipts.search_documents(s, rows["4"], "amazon")
        assert receipts.search_documents(s, rows["4"], str(hits[-1].id))[0].id == hits[-1].id  # ID zuerst
        assert [d.id for d in hits] == [203, 202]  # zeitlich nächstes zuerst
        receipts.set_fixed(s, "Vermieter Meier", None)
        assert receipts.fixed_documents(s) == {}


def test_receipts_running_payment_follows_newest_document(db, settings):
    """Strom/Gas: Abbuchungen gehören zum jeweils neuesten Dokument des Versorgers bis zum Buchungstag."""
    settings.receipts_min_amount = 20
    with db() as s:
        s.add(Document(id=301, title="Stromvertrag", correspondent="Stadtwerke", created=date(2025, 1, 10), tags=[]))
        s.add(Document(id=302, title="Jahresabrechnung 2025", correspondent="Stadtwerke", created=date(2026, 2, 5), tags=[]))
        s.add(Document(id=303, title="Anderer Versorger", correspondent="Gaswerk", created=date(2026, 3, 1), tags=[]))
        s.add(Document(id=304, title="Leistungsabrechnung", correspondent="Stadtwerke", kind="reimbursement",
                       created=date(2026, 2, 20), tags=[]))  # zählt nicht als Beleg für den Beitrag
    txs = [tx("1", date(2025, 6, 1), 78.0, "Stadtwerke Musterstadt", "Abschlag Juni"),
           tx("2", date(2026, 1, 1), 78.0, "Stadtwerke Musterstadt", "Abschlag Januar"),
           tx("3", date(2026, 3, 1), 85.0, "Stadtwerke Musterstadt", "Abschlag März")]
    with db() as s:
        receipts.check(s, txs, settings)
        row = s.query(ReceiptCheck).filter_by(tx_id="1").one()
        receipts.link(s, row, 301)
        receipts.set_fixed(s, row.counterparty, 301, "latest")
        assert "Stadtwerke" in receipts.fixed_label(s, receipts.fixed_documents(s)["stadtwerke musterstadt"])
    with db() as s:
        receipts.check(s, txs, settings)
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert rows["2"].document_id == 301 and "laufende Zahlung" in rows["2"].note  # vor der Abrechnung: Vertrag
        assert rows["3"].document_id == 302  # nach der Jahresabrechnung: die Abrechnung
        assert rows["1"].document_id == 301 and rows["1"].decided  # deine Zuordnung bleibt


def test_receipt_search_and_always_in_ui(client, mock_api):
    mock_api.get(f"{FIREFLY}/api/v1/transactions").respond(json={"data": [
        {"type": "transactions", "id": "600", "attributes": {"transactions": [{
            "transaction_journal_id": "950", "type": "withdrawal", "date": "2026-10-01T00:00:00+02:00", "amount": "900.00",
            "description": "Miete Oktober", "destination_name": "Vermieter Meier"}]}}],
        "meta": {"pagination": {"total_pages": 1}}})
    mock_api.get(url__regex=r".*/api/documents/\?.*query=.*").respond(json={"count": 0, "results": []})
    client.post("/receipts/run")
    with session_scope() as s:
        row_id = s.query(ReceiptCheck).filter_by(tx_id="950").one().id
    page = client.get("/receipts").text
    assert "Beleg suchen: Titel, Absender oder Paperless-ID" in page and "Feste Zuordnungen (0)" in page
    hits = client.get(f"/receipts/{row_id}/search?q=handy").text
    assert "Handyvertrag" in hits and "Das ist der Beleg" in hits
    assert "Handyvertrag" in client.get(f"/receipts/{row_id}/search?q=Vertrag%20handy").text  # Wörter in beliebiger Reihenfolge
    # Einzelabruf: 98765 gibt es nicht (oder keine Berechtigung), 777 ist ganz neu in Paperless (noch nicht im Companion)
    single = next(r for r in mock_api.routes if r.pattern and "\\d+/$" in repr(r.pattern))
    single.side_effect = lambda request: (
        httpx.Response(404) if "/98765/" in request.url.path else
        httpx.Response(200, json={"id": 777, "title": "Mietbescheinigung 2026", "created": "2026-10-02"})
        if "/777/" in request.url.path else httpx.Response(200, json={"content": ""}))
    assert "darf das Dokument nicht sehen" in client.get(f"/receipts/{row_id}/search?q=98765").text
    hits = client.get(f"/receipts/{row_id}/search?q=777").text
    assert "Mietbescheinigung 2026" in hits and "direkt aus Paperless" in hits
    mock_api.get(url__regex=r".*/api/documents/\?.*query=Mietbescheinigung.*").respond(
        json={"count": 1, "results": [{"id": 777, "title": "Mietbescheinigung 2026", "created": "2026-10-02"}]})
    assert "direkt aus Paperless" in client.get(f"/receipts/{row_id}/search?q=Mietbescheinigung").text
    client.post(f"/receipts/{row_id}/link", data={"doc_id": "2"})
    page = client.get("/receipts?state=linked").text
    assert "immer dieses Dokument" in page and "laufende Zahlung" in page
    client.post(f"/receipts/{row_id}/always")
    page = client.get("/receipts?state=linked").text
    assert "feste Zuordnung aufheben" in page and "Feste Zuordnungen (1)" in page
    client.post(f"/receipts/{row_id}/always-off")
    assert "Feste Zuordnungen (0)" in client.get("/receipts").text


def test_several_bookings_one_receipt(client):
    """Raten/Abschläge: mehrere Buchungen dürfen zum selben Beleg gehören – die Seite zeigt Anzahl und Summe."""
    with session_scope() as s:
        for i, amount in enumerate([100.0, 100.0, 50.0]):
            s.add(ReceiptCheck(tx_id=f"r{i}", tx_group_id=f"g{i}", tx_date=date(2026, 9 + i, 1), amount=amount,
                               counterparty="Möbelhaus", description=f"Rate {i + 1}", state="missing"))
    with session_scope() as s:
        ids = [r.id for r in s.query(ReceiptCheck).filter(ReceiptCheck.tx_id.like("r%")).order_by(ReceiptCheck.tx_id)]
    for row_id in ids[:2]:
        client.post(f"/receipts/{row_id}/link", data={"doc_id": "1"})
    assert "2 Buchungen zugeordnet, zusammen 200,00" in client.get("/receipts?state=linked").text
    assert "schon 2 Buchungen (200,00" in client.get(f"/receipts/{ids[2]}/search?q=1").text


def test_receipt_candidates_compare_amounts(db, settings):
    """Vorschläge vergleichen Beträge: gleicher Absender mit anderem Betrag fällt raus, passender Betrag gewinnt."""
    settings.receipts_min_amount = 20
    with db() as s:
        confirmed_invoice(s, 401, "Stadtwerke", date(2026, 9, 1), date(2026, 9, 15), amount=312.4)  # Jahresabrechnung
        s.add(Document(id=402, title="Abschlagsplan", correspondent="Stadtwerke", created=date(2026, 9, 2), tags=[],
                       suggestions={"amount": {"value": 78.0, "confidence": 0.8, "source": "rule"}}))
        s.add(Document(id=403, title="Scan_0001", correspondent=None, created=date(2026, 9, 8), tags=[], review_state="pending",
                       suggestions={"amount": {"value": 129.99, "confidence": 0.8, "source": "rule"}}))
        paid = confirmed_invoice(s, 404, "Versand", date(2026, 9, 1), date(2026, 9, 15), amount=45.0)
        paid.invoice.status = "paid"
        s.flush()
        s.add(PaymentMatch(invoice_id=paid.invoice.id, tx_id="old", tx_group_id="g", tx_date=date(2026, 9, 3), amount=45.0,
                           counterparty="Versand", score=100, state="accepted"))
    txs = [tx("1", date(2026, 9, 10), 78.0, "Stadtwerke Musterstadt", "Abschlag"),
           tx("2", date(2026, 9, 10), 129.99, "Online-Shop", "Bestellung"),
           tx("3", date(2026, 9, 12), 45.0, "Versand", "zweite Bestellung")]
    with db() as s:
        receipts.check(s, txs, settings)
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert [c["id"] for c in rows["1"].candidates] == [402]  # nicht die Jahresabrechnung über 312,40 €
        assert "gleicher Betrag" in rows["1"].candidates[0]["reason"] and "Empfänger passt" in rows["1"].candidates[0]["reason"]
        assert rows["2"].candidates[0]["id"] == 403  # erkannter Betrag eines ungeprüften Dokuments
        assert rows["3"].state == "missing"  # Rechnung schon über eine andere Buchung bezahlt


def test_receipt_pay_invoice_from_receipts_page(client):
    """Belegseite: zugeordnete Buchung direkt als (Teil-)Zahlung der Rechnung übernehmen."""
    with session_scope() as s:
        doc = s.get(Document, 1)
        doc.review_state, doc.invoice.amount, doc.invoice.status, doc.invoice.paid_on = "confirmed", 200.0, "open", None
        for i, amount in enumerate([120.0, 80.0]):
            s.add(ReceiptCheck(tx_id=f"z{i}", tx_group_id=f"g{i}", tx_date=date(2026, 9 + i, 5), amount=amount,
                               counterparty="Stadtwerke", description=f"Rate {i + 1}", state="missing"))
    with session_scope() as s:
        ids = [r.id for r in s.query(ReceiptCheck).filter(ReceiptCheck.tx_id.like("z%")).order_by(ReceiptCheck.tx_id)]
    r = client.post(f"/receipts/{ids[0]}/link", data={"doc_id": "1"})
    assert "Rechnung ist noch offen" in r.text
    page = client.get("/receipts?state=linked").text
    assert "Als bezahlt übernehmen" in page and "+ Teilzahlung" in page
    client.post(f"/receipts/{ids[0]}/pay", data={"mode": "partial"})
    with session_scope() as s:
        inv = s.get(Document, 1).invoice
        assert inv.status == "open" and inv.open_amount == 80.0
    assert "noch 80,00 € offen" in client.get("/receipts?state=linked").text
    client.post(f"/receipts/{ids[1]}/link", data={"doc_id": "1"})
    client.post(f"/receipts/{ids[1]}/pay", data={"mode": "partial"})
    with session_scope() as s:
        inv = s.get(Document, 1).invoice
        assert inv.status == "paid" and inv.paid_on == date(2026, 10, 5)


def test_installments_fixed_by_amount(db, settings):
    """PayPal-Ratenzahlung: nur Buchungen über den Ratenbetrag gehören zum Kreditvertrag, andere PayPal-Zahlungen nicht."""
    settings.receipts_min_amount = 20
    with db() as s:
        s.add(Document(id=601, title="PayPal Ratenzahlung Kreditvertrag", correspondent="PayPal", created=date(2026, 6, 1), tags=[]))
        s.add(Document(id=602, title="Zweiter Ratenkredit", correspondent="PayPal", created=date(2026, 7, 1), tags=[]))
    txs = [tx("1", date(2026, 7, 1), 49.9, "PayPal Europe S.a.r.l.", "Rate 1"),
           tx("2", date(2026, 8, 1), 49.9, "PayPal Europe S.a.r.l.", "Rate 2"),
           tx("3", date(2026, 8, 3), 129.0, "PayPal Europe S.a.r.l.", "Einkauf Online-Shop"),
           tx("4", date(2026, 8, 5), 30.0, "PayPal Europe S.a.r.l.", "Rate Kredit 2")]
    with db() as s:
        receipts.check(s, txs, settings)
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        receipts.link(s, rows["1"], 601)
        receipts.set_fixed(s, rows["1"].counterparty, 601, amount=49.9)
        receipts.link(s, rows["4"], 602)
        receipts.set_fixed(s, rows["4"].counterparty, 602, amount=30.0)  # zweiter Kredit beim selben Empfänger
        fixed = receipts.fixed_documents(s)
        assert receipts.has_fixed(fixed, "PayPal Europe S.a.r.l.", 49.9) and not receipts.has_fixed(fixed, "PayPal Europe", 129.0)
    with db() as s:
        receipts.check(s, [*txs, tx("5", date(2026, 9, 5), 30.0, "PayPal Europe S.a.r.l.", "Rate Kredit 2")], settings)
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert rows["2"].document_id == 601 and "Rate 49,90 €" in rows["2"].note
        assert rows["5"].document_id == 602
        assert rows["3"].state != "linked"  # normaler PayPal-Einkauf bleibt offen
        receipts.set_fixed(s, "PayPal Europe S.a.r.l.", None, amount=49.9)  # eine Rate aufheben, die andere bleibt
        assert len(receipts.fixed_documents(s)["paypal europe"]) == 1


def test_receipts_follow_payments_on_invoice_immediately(client):
    """Zahlung/Teilzahlung an der Rechnung übernommen: die Buchung gilt auf der Belegseite sofort als belegt
    (ohne neuen Firefly-Lauf) – und wird wieder offen, wenn die Zahlung gelöst wird."""
    from app import payments
    from tests.test_payments import tx as make_tx

    with session_scope() as s:
        doc = s.get(Document, 1)
        doc.review_state, doc.invoice.amount, doc.invoice.status = "confirmed", 200.0, "open"
        s.add(ReceiptCheck(tx_id="p1", tx_group_id="g1", tx_date=date(2026, 9, 5), amount=120.0, counterparty="Stadtwerke",
                           state="candidate", candidates=[{"id": 1, "title": "x", "reason": "gleicher Absender", "score": 60}]))
    with session_scope() as s:
        payments.add_partial(s, s.get(Document, 1), make_tx("p1", date(2026, 9, 5), 120.0, "Stadtwerke"))
    page = client.get("/receipts").text
    assert "Vorschlag prüfen" not in page
    with session_scope() as s:
        row = s.query(ReceiptCheck).filter_by(tx_id="p1").one()
        assert row.state == "linked" and row.document_id == 1 and row.note == "über den Zahlungsabgleich"
    with session_scope() as s:
        payments.remove_partial(s, s.get(Document, 1), "p1")
    client.get("/receipts")
    with session_scope() as s:
        assert s.query(ReceiptCheck).filter_by(tx_id="p1").one().state == "candidate"


def test_receipts_show_firefly_details(client, mock_api):
    """Offene Belege zeigen Kategorie, Tags, Firefly-Abo, Budget, Konto, IBAN und Notiz aus Firefly – und der
    Schnellfilter findet sie darüber."""
    mock_api.get(f"{FIREFLY}/api/v1/transactions").respond(json={"data": [
        {"type": "transactions", "id": "610", "attributes": {"transactions": [{
            "transaction_journal_id": "961", "type": "withdrawal", "date": "2026-10-03T00:00:00+02:00", "amount": "54.20",
            "description": "Kartenzahlung", "destination_name": "Baumarkt Muster", "destination_iban": "DE89 3704 0044 0532 0130 00",
            "source_name": "Girokonto", "category_name": "Haus & Garten", "tags": ["Renovierung"], "budget_name": "Haushalt",
            "bill_name": None, "notes": "Farbe fürs Bad"}]}}],
        "meta": {"pagination": {"total_pages": 1}}})
    mock_api.get(url__regex=r".*/api/documents/\?.*query=.*").respond(json={"count": 0, "results": []})
    client.post("/receipts/run")
    with session_scope() as s:
        row = s.query(ReceiptCheck).filter_by(tx_id="961").one()
        assert (row.category, row.tags, row.budget, row.account) == ("Haus & Garten", ["Renovierung"], "Haushalt", "Girokonto")
        assert row.iban == "DE89370400440532013000" and row.notes == "Farbe fürs Bad"
    page = client.get("/receipts").text
    assert "Haus &amp; Garten" in page and ">Renovierung<" in page and ">Haushalt<" in page
    assert "von Girokonto · IBAN DE89 3704 0044 0532 0130 00" in page and "<strong>Notiz:</strong> Farbe fürs Bad" in page and "data-rc-show=\"notes\"" in page
    assert "renovierung" in page.split('id="tx-')[1].split(">")[0]  # im Schnellfilter-Text


def test_receipts_bulk_ignore_and_hide_counterparties(client):
    """Gesammelt: angehakte offene Buchungen „kein Beleg nötig“ bzw. ihre Empfänger ausblenden (auch die übrigen
    Buchungen dieser Empfänger). Bereits erledigte Buchungen werden nicht angefasst."""
    from app import receipts

    with session_scope() as s:
        for i, (who, state) in enumerate([("Tankstelle Nord", "missing"), ("Tankstelle Nord", "candidate"),
                                          ("Supermarkt", "missing"), ("Bäckerei", "missing"), ("Kino", "linked")]):
            s.add(ReceiptCheck(tx_id=f"b{i}", tx_group_id=f"gb{i}", tx_date=date(2026, 10, 1 + i), amount=60.0 + i,
                               counterparty=who, state=state, category="Auto" if "Tank" in who else "Essen"))
        s.flush()
        ids = {r.tx_id: r.id for r in s.query(ReceiptCheck)}
    page = client.get("/receipts").text
    assert 'data-facet="category"' in page and 'id="rc-bulk"' in page and page.count('class="rc-pick"') == 4
    r = client.post("/receipts-bulk", data={"op": "ignore", "id": [ids["b3"], ids["b4"]], "state": "open"})
    assert "1 Buchung als „kein Beleg nötig“ markiert" in r.text  # die zugeordnete (b4) bleibt, wie sie ist
    r = client.post("/receipts-bulk", data={"op": "ignore-counterparty", "id": [ids["b0"], ids["b2"]], "state": "open"})
    assert "2 Empfänger ausgeblendet" in r.text and "3 Buchungen" in r.text
    with session_scope() as s:
        rows = {r.tx_id: r for r in s.query(ReceiptCheck)}
        assert rows["b1"].state == "ignored" and rows["b1"].note == "Empfänger ausgeblendet"  # nicht angehakt, gleicher Empfänger
        assert rows["b3"].state == "ignored" and rows["b3"].decided and rows["b4"].state == "linked"
        assert {"Tankstelle Nord", "Supermarkt"} <= set(receipts.ignored_counterparties(s))
    assert "Nichts angehakt" in client.post("/receipts-bulk", data={"op": "ignore", "state": "open"}).text


def test_apply_rule_to_existing_inbox_documents(client):
    """Regel gesammelt auf bestehende Dokumente anwenden – gefiltert auf den Tag „Inbox“. Vorgemerkt wird nur, was
    fehlt; der Tag „Inbox“ bleibt erhalten."""
    from app import metadata

    with session_scope() as s:
        add_docs(s, "Stadtwerke", 60, ["Haus"], start=300)  # 55 von 60 mit „Haus“ → Regelvorschlag
        for i in range(4):  # noch zu bearbeiten: in der Inbox, Tag „Haus“ fehlt
            s.get(Document, 300 + i).tags = ["Inbox"]
        s.get(Document, 304).tags = []  # abweichend, aber nicht in der Inbox
    client.get("/rules")
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="Stadtwerke").one().id
    assert "Auf bestehende anwenden" in client.get("/rules").text
    page = client.get(f"/rules/{pid}/docs?group=changed").text
    assert page.count('class="rd-pick"') == 5 and '<option value="Inbox"' in page and "Regel anwenden (vormerken)" in page
    page = client.get(f"/rules/{pid}/docs?group=changed&tag=Inbox").text
    assert page.count('class="rd-pick"') == 4 and "Stadtwerke 4<" not in page
    back = f"/rules/{pid}/docs?group=changed&tag=Inbox"
    r = client.post(f"/rules/proposals/{pid}", data={"action": "fix", "fix": ["300", "301", "302", "303"], "back": back})
    assert "Für 4 Dokumente vorgemerkt" in r.text and "Dokumente zur Regel" in r.text
    with session_scope() as s:
        doc = s.get(Document, 300)
        assert doc.meta_pending and "tag:Haus" in doc.meta_accepted
        tags, _, _ = metadata.effective(doc.tags, doc.correspondent, doc.document_type, doc.meta_accepted)
        assert tags == ["Inbox", "Haus"]  # Inbox bleibt, Haus kommt dazu
        assert not s.get(Document, 304).meta_accepted  # nicht angehakt
    # danach sind sie nicht mehr „abweichend“
    assert client.get(f"/rules/{pid}/docs?group=changed&tag=Inbox").text.count('class="rd-pick"') == 0


def test_misassigned_documents_are_found(client):
    """Dokumente der Stadtwerke, die fälschlich beim Energieversorger stehen und dessen Tags tragen: Sie stehen nicht
    mehr unter „Schon passend“, sondern unter „Absender fraglich“ – und die Text-Regel der Stadtwerke entsteht trotz
    der falsch zugeordneten Dokumente (wenige Fremdtreffer sind erlaubt)."""
    TEXT_EV = "Energie Nord AG · www.energie-nord.de · IBAN DE12 5001 0517 0648 4898 90 · Kundennummer: 9988-77"
    with session_scope() as s:
        for i in range(8):
            add_text_doc(s, 700 + i, "Stadtwerke", TEXT_SW)
        for i in range(8):
            add_text_doc(s, 720 + i, "Energie Nord", TEXT_EV)
        for i in range(2):  # falsch zugeordnet
            add_text_doc(s, 740 + i, "Energie Nord", TEXT_SW)
        for d in s.query(Document).filter(Document.id >= 700, Document.id < 750):
            d.tags, d.document_type = (["Strom"], "Rechnung") if d.correspondent == "Energie Nord" else (["Wasser"], "Rechnung")
    client.get("/rules")
    with session_scope() as s:
        text_rule = s.query(RuleProposal).filter_by(correspondent="text:Stadtwerke").one_or_none()
        assert text_rule is not None  # trotz 2 Fremdtreffern bei Energie Nord
        pid = s.query(RuleProposal).filter_by(correspondent="Energie Nord").one().id
    page = client.get("/rules").text
    assert "2 Absender fraglich" in page
    page = client.get(f"/rules/{pid}/docs?group=matched").text
    assert "Brief 740" not in page and "Brief 720" in page  # nicht mehr „schon passend“
    page = client.get(f"/rules/{pid}/docs?group=suspect").text
    assert "Brief 740" in page and "Energie Nord → <strong>Stadtwerke</strong>" in page and "Passenden Absender vormerken" in page
    with session_scope() as s:
        tid = s.query(RuleProposal).filter_by(correspondent="text:Stadtwerke").one().id
    page = client.get(f"/rules/{tid}/docs?group=conflicts").text  # wie im Screenshot: Text-Regel, „Anderer Absender“
    assert "Korrespondent: Energie Nord → <strong>Stadtwerke</strong>" in page
    assert "Korrespondent → „Stadtwerke“ vormerken" in page and "zu allgemein" in page
    r = client.post(f"/rules/proposals/{pid}", data={"action": "fix", "fix": ["740", "741"],
                                                      "back": f"/rules/{pid}/docs?group=suspect"})
    assert "Für 2 Dokumente vorgemerkt" in r.text
    with session_scope() as s:
        assert s.get(Document, 740).meta_accepted["correspondent"]["value"] == "Stadtwerke"


def test_rule_document_actions(client):
    """Aktionen direkt am Dokument (ohne Aufklappen): passt so – ausblenden / wieder einblenden, Merkmal aus der Regel
    entfernen, Merkmal als eigenes markieren, anderen Korrespondenten vormerken."""
    TEXT_UM = "Unitymedia GmbH · Postfach · www.vodafone.de · Kundennummer: 555-111"
    with session_scope() as s:
        for i in range(6):
            add_text_doc(s, 760 + i, "Vodafone Team", "Vodafone GmbH · www.vodafone.de · USt-IdNr. DE273235141")
        for i in range(2):
            add_text_doc(s, 780 + i, "Unitymedia", TEXT_UM)
    client.get("/rules")
    with session_scope() as s:
        p = s.query(RuleProposal).filter_by(correspondent="text:Vodafone Team").one()
        pid, terms = p.id, list(p.match_terms)
    assert "domain:vodafone.de" in terms
    base = f"/rules/{pid}/docs?group=conflicts"
    page = client.get(base).text
    head = page.split("Brief 780")[1].split("</summary>")[0]  # alles ohne Aufklappen in der Zeile
    assert "passt so – ausblenden" in head and "aus Regel entfernen" in head and "gehört mir" in head
    assert 'name="corr_780"' in head and 'value="corr|780"' in head
    # passt so → ausgeblendet, wieder einblenden
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "hide|780", "back": base})
    assert "Ausgeblendet" in r.text and "Brief 780" not in client.get(base).text
    page = client.get(f"/rules/{pid}/docs?group=hidden").text
    assert "Ausgeblendet (1)" in page and "Brief 780" in page and "wieder einblenden" in page
    client.post(f"/rules/{pid}/docs/act", data={"act": "unhide|780", "back": base})
    assert "Brief 780" in client.get(base).text
    # gesammelt ausblenden und wieder einblenden (Haken aus der Leiste „Angehakte“)
    assert "✓ passt so – ausblenden</button>" in client.get(base).text.split('id="rd-fix"')[1].split("</form>")[0]
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "hide-many|", "fix": ["780", "781"], "back": base})
    assert "2 Dokumente als „passt so“ ausgeblendet" in r.text and "Anderer Absender (0)" in r.text
    page = client.get(f"/rules/{pid}/docs?group=hidden").text
    assert "Ausgeblendet (2)" in page and 'value="unhide-many|"' in page
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "unhide-many|", "fix": ["780", "781"], "back": base})
    assert "2 Dokumente wieder eingeblendet" in r.text and "Anderer Absender (2)" in r.text
    assert "Nichts angehakt" in client.post(f"/rules/{pid}/docs/act", data={"act": "hide-many|", "back": base}).text
    # anderer Korrespondent
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "corr|781", "corr_781": "Unitymedia Kabel", "back": base})
    assert "Korrespondent „Unitymedia Kabel“ vorgemerkt" in r.text
    with session_scope() as s:
        assert s.get(Document, 781).meta_accepted["correspondent"]["value"] == "Unitymedia Kabel"
    # zu allgemeines Merkmal entfernen → keine Konflikte mehr
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "drop|domain:vodafone.de", "back": base})
    assert "aus der Regel entfernt" in r.text
    with session_scope() as s:
        p = s.get(RuleProposal, pid)
        assert "domain:vodafone.de" not in p.match_terms and p.edited
    assert "Anderer Absender (0)" in client.get(f"/rules/{pid}/docs").text
    # gehört mir
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "own|vat:DE273235141", "back": base})
    assert "eigenes Merkmal" in r.text


def test_add_text_term_to_rule(client, mock_api):
    """Merkmal „Text“ ergänzen (oder-verknüpft): Paperless-Volltextsuche findet die Dokumente, sie erscheinen unter
    „Erkannt“; neue Dokumente werden beim Lesen geprüft; das Paperless-Muster enthält den Text."""
    from app import identifiers
    from app import rules as rr

    with session_scope() as s:
        for i in range(6):
            add_text_doc(s, 800 + i, "Vodafone Team", "Vodafone GmbH · USt-IdNr. DE273235141")
        for i in range(3):  # Briefe ohne USt-IdNr., aber mit Firmenname
            add_text_doc(s, 820 + i, "Vodafone Team", "Vodafone Kabel Deutschland · Ihre Bestellung")
    client.get("/rules")
    with session_scope() as s:
        pid = s.query(RuleProposal).filter_by(correspondent="text:Vodafone Team").one().id
    assert "Nicht erkannt (3)" in client.get(f"/rules/{pid}/docs").text
    import httpx

    listing = next(r for r in mock_api.routes if "'/api/documents/'" in repr(r.pattern))
    plain = listing.return_value
    listing.side_effect = lambda req: httpx.Response(200, json={"count": 3, "next": None, "results": [
        {"id": 820}, {"id": 821}, {"id": 822}]}) if "Kabel" in req.url.params.get("query", "") else plain
    page = client.get(f"/rules/{pid}/docs").text
    assert "Merkmale (eines genügt)" in page and 'name="new_term"' in page
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "add|", "new_term": "Vodafone  Kabel Deutschland",
                                                    "back": f"/rules/{pid}/docs"})
    assert "Text „Vodafone Kabel Deutschland“ als weiteres Merkmal ergänzt" in r.text and "in 3 Dokumenten gefunden" in r.text
    page = client.get(f"/rules/{pid}/docs").text
    assert "Erkannt (9)" in page and "Nicht erkannt (0)" in page
    with session_scope() as s:
        p = s.get(RuleProposal, pid)
        assert "text:Vodafone Kabel Deutschland" in p.match_terms and p.edited
        assert r"Vodafone\s+Kabel\s+Deutschland" in rr.text_regex(p.match_terms)
        # neues Dokument: beim Lesen gefunden
        doc = Document(id=830, title="Neu", tags=[], extraction_state="skipped")
        identifiers.store(doc, "VODAFONE KABEL\\nDEUTSCHLAND GmbH".replace("\\n", "\n"), identifiers.phrases(s))
        assert doc.identifiers["text"] == ["Vodafone Kabel Deutschland"]
    r = client.post(f"/rules/{pid}/docs/act", data={"act": "add|", "new_term": "DE89 3704 0044 0532 0130 00",
                                                    "back": f"/rules/{pid}/docs"})
    assert "IBAN DE89370400440532013000 als weiteres Merkmal" in r.text
    assert "Bitte mindestens 4 Zeichen" in client.post(f"/rules/{pid}/docs/act", data={"act": "add|", "new_term": "ab"}).text


def test_mismatch_overview(client):
    """Gesamtliste über alle Text-Regeln: Fehlzuordnungen beider Absender auf einer Seite, filterbar, gesammelt
    vormerken bzw. ausblenden."""
    TEXT_EV = "Energie Nord AG · www.energie-nord.de · IBAN DE12 5001 0517 0648 4898 90 · Kundennummer: 9988-77"
    with session_scope() as s:
        for i in range(8):
            add_text_doc(s, 700 + i, "Stadtwerke", TEXT_SW)
            add_text_doc(s, 720 + i, "Energie Nord", TEXT_EV)
        add_text_doc(s, 740, "Energie Nord", TEXT_SW)  # gehört zu Stadtwerke
        add_text_doc(s, 741, "Stadtwerke", TEXT_EV)  # gehört zu Energie Nord
        add_text_doc(s, 742, None, TEXT_EV)  # ohne Korrespondent
        s.get(Document, 742).tags = ["Inbox"]
    page = client.get("/rules").text
    assert "Mögliche Fehlzuordnungen (3)" in page
    page = client.get("/rules/fehlzuordnungen").text
    assert page.count('class="mm-pick"') == 3 and "Brief 740" in page and "Brief 741" in page and "Brief 742" in page
    assert client.get("/rules/fehlzuordnungen?tag=Inbox").text.count('class="mm-pick"') == 1
    assert client.get("/rules/fehlzuordnungen?ziel=Stadtwerke").text.count('class="mm-pick"') == 1
    assert client.get("/rules/fehlzuordnungen?art=empty").text.count('class="mm-pick"') == 1
    page = client.get("/rules/fehlzuordnungen").text
    import re
    picks = dict(v.split(":") for v in re.findall(r'name="pick" value="([^"]+)"', page))
    r = client.post("/rules/fehlzuordnungen", data={"op": "fix", "pick": [f"740:{picks['740']}", f"742:{picks['742']}"]})
    assert "Für 2 Dokumente den passenden Absender vorgemerkt" in r.text
    r = client.post("/rules/fehlzuordnungen", data={"op": "hide", "pick": [f"741:{picks['741']}"]})
    assert "1 Dokument als „passt so“ ausgeblendet" in r.text
    with session_scope() as s:
        assert s.get(Document, 740).meta_accepted["correspondent"]["value"] == "Stadtwerke"
        assert s.get(Document, 742).meta_accepted["correspondent"]["value"] == "Energie Nord"
    assert "Keine möglichen Fehlzuordnungen" in client.get("/rules/fehlzuordnungen").text


def test_probe_rules_on_existing_documents(client):
    """Probe: alle angelegten/freigegebenen Regeln zusammen auf die vorhandenen Dokumente – mehrdeutig, abweichend,
    ergänzend, passt. Nur lesend."""
    from sqlalchemy import select

    rule_proposals = rules
    TEXT_EV = "Energie Nord AG · www.energie-nord.de · IBAN DE12 5001 0517 0648 4898 90 · Kundennummer: 9988-77"
    with session_scope() as s:
        for i in range(8):
            add_text_doc(s, 700 + i, "Stadtwerke", TEXT_SW)
            add_text_doc(s, 720 + i, "Energie Nord", TEXT_EV)
        add_text_doc(s, 740, "Energie Nord", TEXT_SW)  # weicht ab: Regel sagt Stadtwerke
        add_text_doc(s, 742, None, TEXT_EV)  # würde ergänzt
        add_text_doc(s, 743, None, TEXT_SW + " " + TEXT_EV)  # beide Regeln: mehrdeutig
    page = client.get("/rules").text
    assert "Probe: Regeln auf vorhandene Dokumente" in page and 'href="/rules/probe"' in page  # immer erreichbar, auch im Menü
    assert "noch keine Regel" in client.get("/rules/probe").text  # nichts freigegeben
    with session_scope() as s:  # offene Vorschläge schon vor dem Freigeben ausprobieren
        assert {e["id"] for e in rule_proposals.probe(s, scope="alle")["groups"]["ambiguous"]} == {743}
    assert "Brief 743" in client.get("/rules/probe?umfang=alle").text
    with session_scope() as s:
        for p in s.scalars(select(RuleProposal).where(RuleProposal.trigger == "content")):
            p.state = "created" if p.condition == "Stadtwerke" else "approved"
        s.add(RuleProposal(correspondent="Stadtwerke", trigger="correspondent", condition="Stadtwerke", tags=["Strom"],
                           state="created"))
        s.get(Document, 700).tags = ["Strom"]
    assert "Probe: Regeln auf vorhandene Dokumente" in client.get("/rules").text
    with session_scope() as s:
        r = rule_proposals.probe(s)
        g = {k: {e["id"]: e for e in v} for k, v in r["groups"].items()}
        assert set(g["ambiguous"]) == {743} and "Energie Nord / Stadtwerke" in g["ambiguous"][743]["problems"][0]
        assert set(g["differs"]) == {740} and g["differs"][740]["corr_to"] == "Stadtwerke"
        assert g["differs"][740]["add"] == ["Strom"]  # Stufe 2 mit dem Korrespondenten aus Stufe 1
        assert 742 in g["fills"] and g["fills"][742]["corr_to"] == "Energie Nord"
        assert 701 in g["fills"] and g["fills"][701]["add"] == ["Strom"] and 700 in g["ok"]
        assert 720 in g["ok"]
        only_created = {k: {e["id"] for e in v} for k, v in rule_proposals.probe(s, with_approved=False)["groups"].items()}
        assert 742 not in only_created["fills"] and 743 not in only_created["ambiguous"]  # Energie Nord nur freigegeben
    page = client.get("/rules/probe").text
    assert "nur auf <strong>neu eingehende</strong>" in page and "Brief 743" in page  # Mehrdeutige zuerst
    assert "Brief 740" in client.get("/rules/probe?gruppe=differs").text
    assert "Brief 743" not in client.get("/rules/probe?gruppe=ambiguous&nur_angelegt=1").text
    # Nur die Inbox: wie gut würden die Regeln sie einsortieren? Ergänzungen gleich vormerken
    with session_scope() as s:
        for doc_id in (742, 743, 701):
            s.get(Document, doc_id).tags = [*s.get(Document, doc_id).tags, "Inbox"]
        add_text_doc(s, 744, None, "Brief ohne Merkmale")
        s.get(Document, 744).tags = ["Inbox"]
    with session_scope() as s:
        r = rule_proposals.probe(s, tag="inbox")
        assert r["total"] == 4 and {k: {e["id"] for e in v} for k, v in r["groups"].items()} == {
            "ambiguous": {743}, "differs": set(), "fills": {742, 701}, "ok": set(), "none": {744}}
        assert r["groups"]["none"][0]["why"] == "empty" and r["why"] == {"empty": 1}
        # Nicht erkannt ≠ richtig: Grund je Dokument
        add_text_doc(s, 745, "Energie Nord", "Brief ohne Merkmale")  # Regel für Energie Nord erkennt ihn nicht
        add_text_doc(s, 746, "Bäckerei", "Brief ohne Merkmale")  # für diesen Absender gibt es keine Regel
        s.add(Document(id=747, title="Brief 747", correspondent=None, tags=[]))  # noch nicht gelesen
        s.flush()
        why = {e["id"]: e["why"] for e in rule_proposals.probe(s)["groups"]["none"]}
        assert why[745] == "missed" and why[746] == "no_rule" and why[747] == "unscanned"
    page = client.get("/rules/probe?tag=Inbox").text
    assert "erkennt keine Regel" in client.get("/rules/probe?tag=Inbox&gruppe=none").text
    assert "Nicht erkannt heißt nicht" in client.get("/rules/probe?gruppe=none").text
    assert "4 Dokumente mit Tag „Inbox“" in page and "50 % eindeutig erledigt" in page and 'value="742"' in page
    assert "Nur „Inbox“" in client.get("/rules/probe").text
    r = client.post("/rules/probe", data={"tag": "Inbox", "gruppe": "fills", "pick": ["742", "701", "743"]})
    assert "Für 2 Dokumente vorgemerkt" in r.text  # mehrdeutige nie
    with session_scope() as s:
        assert s.get(Document, 742).meta_accepted["correspondent"]["value"] == "Energie Nord"
        assert s.get(Document, 701).meta_accepted["tag:Strom"]["source"] == "rule"
        assert not (s.get(Document, 743).meta_accepted or {}).get("correspondent")
        assert {e["id"] for e in rule_proposals.probe(s, tag="Inbox")["groups"]["ok"]} == {742, 701}  # jetzt passend
