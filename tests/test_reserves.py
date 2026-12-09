from datetime import date

from app import recurring, reserves
from app.models import Contract, Document
from tests.test_recurring import tx


def test_reserves_for_quarterly_and_yearly(db):
    today = date(2026, 11, 26)
    with db() as s:
        doc = Document(id=800, title="Tierversicherung", correspondent="Tierversicherung Pfote", kind="contract", tags=[])
        doc.contract = Contract(name="Tierversicherung", provider="Tierversicherung Pfote")
        doc.contract.set_payment(90.0, 3)
        s.add(doc)
        yearly = Contract(name="Kfz-Versicherung", start_date=date(2026, 3, 1))
        yearly.set_payment(480.0, 12)
        monthly = Contract(name="Handy")
        monthly.set_payment(20.0, 1)
        s.add_all([yearly, monthly])
    with db() as s:  # Zahltermine der Tierversicherung aus Firefly: zuletzt 13.09., nächste 13.12.
        recurring.run(s, [tx(i, d, 90.0, "Tierversicherung Pfote") for i, d in
                          enumerate([date(2025, 12, 13), date(2026, 3, 13), date(2026, 6, 13), date(2026, 9, 13)])])
    with db() as s:
        rv = reserves.collect(s, today)
        by = {r.contract.label: r for r in rv["rows"]}
        assert by["Tierversicherung"].monthly == 30.0 and by["Tierversicherung"].next == date(2026, 12, 13)
        assert by["Tierversicherung"].source == "Firefly" and by["Tierversicherung"].saved == round(90 * 74 / 91, 2)  # 74 von 91 Tagen
        assert by["Kfz-Versicherung"].next == date(2027, 3, 1) and by["Kfz-Versicherung"].monthly == 40.0
        assert by["Kfz-Versicherung"].saved == round(480 * 270 / 365, 2)
        assert rv["monthly_reserve"] == 70.0  # nur nicht monatliche
        assert by["Handy"].saved is None or by["Handy"].interval == 1


def test_contract_form_payment_and_interval(db, settings):
    from app import pipeline

    with db() as s:
        doc = Document(id=801, title="Versicherung", tags=[], kind="contract", review_state="pending", suggestions={})
        s.add(doc)
        pipeline.apply_values(s, doc, "contract", pipeline.parse_values("contract", {
            "name": "Versicherung", "payment_amount": "120,00", "payment_interval": "12"}))
        assert doc.contract.monthly_cost == 10.0 and doc.contract.payment == 120.0 and doc.contract.interval == 12
        pipeline.apply_values(s, doc, "contract", pipeline.parse_values("contract", {"name": "X", "monthly_cost": "9,99"}))
        assert doc.contract.payment == 9.99 and doc.contract.interval == 1  # ältere Eingabe ohne Intervall


def test_horizons_and_monthly_plan(db):
    today = date(2026, 11, 27)
    with db() as s:
        yearly = Contract(name="Kfz", start_date=date(2026, 3, 1))
        yearly.set_payment(480.0, 12)
        quarterly = Contract(name="Tier", start_date=date(2026, 12, 15))
        quarterly.set_payment(90.0, 3)
        monthly = Contract(name="Handy", start_date=date(2026, 1, 3))
        monthly.set_payment(20.0, 1)
        s.add_all([yearly, quarterly, monthly])
    with db() as s:
        rv = reserves.collect(s, today)
        h = {x["months"]: x for x in rv["horizons"]}
        assert h[1] == {"months": 1, "total": 110.0, "rare": 90.0}  # Handy 03.12. + Tier 15.12.
        assert h[12]["rare"] == 480.0 + 4 * 90.0
        plan = {m["label"]: m for m in rv["plan"]}
        assert plan["Dezember 2026"]["rare"] == 90.0 and plan["März 2027"]["rare"] == 570.0  # Kfz + Tier im März
        assert plan["Dezember 2026"]["saving"] == 70.0  # 40 + 30 pro Monat
        assert len(rv["plan"]) == 12


def test_contract_that_ends_automatically_stops_in_plan(db):
    """Vertrag über 3 Monate (Januar bis März), verlängert sich nicht: Zahlungen nur Januar–März, nicht jeden Monat.
    Ebenso mit festem Laufzeitende; ein vierteljährlicher Vertrag spart nach seinem Ende nichts mehr an."""
    today = date(2026, 12, 7)
    with db() as s:
        kurz = Contract(name="Kurzvertrag", provider="Kurz", start_date=date(2027, 1, 1), initial_term_months=3,
                        renewal_mode="none", status="active")
        kurz.set_payment(50.0, 1)
        fest = Contract(name="Festes Ende", provider="Fest", start_date=date(2026, 6, 15), end_date=date(2027, 2, 28),
                        renewal_mode="none", status="active")
        fest.set_payment(20.0, 1)
        quartal = Contract(name="Quartal", provider="Q", start_date=date(2026, 3, 1), end_date=date(2027, 3, 31),
                           renewal_mode="none", status="active")
        quartal.set_payment(90.0, 3)
        vorbei = Contract(name="Längst vorbei", provider="V", start_date=date(2025, 1, 1), initial_term_months=6,
                          renewal_mode="none", status="active")
        vorbei.set_payment(10.0, 1)
        s.add_all([kurz, fest, quartal, vorbei])
        s.flush()
        data = reserves.collect(s, today)
    labels = {r.contract.label for r in data["rows"]}
    assert "Längst vorbei" not in labels  # automatisch beendet – keine Zahlungen, keine Rücklage
    plan = {m["label"]: m for m in data["plan"]}

    def paid(month, name):
        return [x["amount"] for x in plan[month]["due"] if x["label"] == name]

    assert paid("Dezember 2026", "Kurzvertrag") == []
    assert [paid(m, "Kurzvertrag") for m in ("Januar 2027", "Februar 2027", "März 2027")] == [[50.0], [50.0], [50.0]]
    assert all(paid(m, "Kurzvertrag") == [] for m in ("April 2027", "Mai 2027", "November 2027"))
    assert paid("Februar 2027", "Festes Ende") == [20.0] and paid("März 2027", "Festes Ende") == []
    assert paid("März 2027", "Quartal") == [90.0] and paid("Juni 2027", "Quartal") == []
    # nach dem Ende des Quartalsvertrags wird nichts mehr angespart
    assert plan["Dezember 2026"]["saving"] == 30.0 and plan["April 2027"]["saving"] == 0.0
    six = next(h for h in data["horizons"] if h["months"] == 6)
    assert six["total"] == 3 * 50.0 + 3 * 20.0 + 90.0  # Kurz: 3×, Fest: Dez–Feb, Quartal: März


def test_fixed_costs_skip_contracts_that_ended_automatically(db):
    from app import events

    today = date(2026, 12, 7)
    with db() as s:
        laufend = Contract(name="Laufend", provider="L", renewal_mode="indefinite", status="active", monthly_cost=30.0)
        bald = Contract(name="Endet bald", provider="B", start_date=date(2026, 11, 1), initial_term_months=3,
                        renewal_mode="none", status="active", monthly_cost=20.0)
        vorbei = Contract(name="Vorbei", provider="V", start_date=date(2025, 1, 1), initial_term_months=6,
                          renewal_mode="none", status="active", monthly_cost=10.0)
        s.add_all([laufend, bald, vorbei])
        s.flush()
        assert events.monthly_fixed_costs(s, today) == 50.0


def test_overview_days_and_contract_payments(settings, mock_api):
    """Übersicht: Zeitraum einstellbar; regelmäßige Vertragszahlungen nur, wenn eingeschaltet – und nur bis zum
    Vertragsende. Die Kachel „Nächste Frist“ zeigt weiter nur echte Fristen."""
    from datetime import timedelta

    from fastapi.testclient import TestClient

    from app.db import session_scope
    from app.main import create_app
    from app.models import Invoice
    from tests.test_pipeline import run_all

    with TestClient(create_app(settings, start_worker=False)) as client:
        run_all(session_scope, settings)
        from datetime import datetime
        from zoneinfo import ZoneInfo

        today = datetime.now(ZoneInfo("Europe/Berlin")).date()  # wie die App
        with session_scope() as s:
            abo = Contract(name="Musikdienst", provider="Musik", start_date=today + timedelta(days=3), renewal_mode="indefinite",
                           notice_value=1, notice_unit="months", notice_to="any", status="active")
            abo.set_payment(9.99, 1)
            kurz = Contract(name="Kurzmiete", provider="Garage", start_date=today + timedelta(days=5), initial_term_months=1,
                            renewal_mode="none", status="active")
            kurz.set_payment(40.0, 1)
            doc = Document(id=860, title="Rechnung spät", kind="invoice", tags=[], review_state="confirmed")
            doc.invoice = Invoice(issuer="Spät GmbH", amount=10.0, due_date=today + timedelta(days=45), status="open")
            s.add_all([abo, kurz, doc])
        page = client.get("/").text
        assert "Nächste 60 Tage" in page and "Spät GmbH" in page and "tag-payment" not in page
        settings.overview_days = 30
        page = client.get("/").text
        assert "Nächste 30 Tage" in page and "Spät GmbH" not in page
        settings.overview_contract_payments = True
        page = client.get("/").text
        assert page.count(">Musikdienst</a>") == 1 and page.count(">Kurzmiete</a>") == 1  # Kurzmiete: nur ein Monat
        assert "9,99 € monatlich" in page and "tag-payment" in page
        settings.overview_days = 70
        page = client.get("/").text
        pay_rows = [r for r in page.split('<tr class="ev-')[1:] if r.startswith("payment")]
        assert sum(">Musikdienst</a>" in r for r in pay_rows) >= 2
        assert sum(">Kurzmiete</a>" in r for r in pay_rows) == 1  # endet nach einem Monat
        assert any(r.startswith("term_end") and ">Kurzmiete</a>" in r for r in page.split('<tr class="ev-')[1:])
        assert "Nächste Frist" in page and "Musikdienst (" not in page.split("Nächste Frist")[1][:300]
