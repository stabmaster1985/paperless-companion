"""Schnittstelle für andere Programme (z.B. das Firefly Dashboard): anstehende Zahlungen als JSON – nur lesend.

Enthält offene Rechnungen (auch Lastschriften und Rechnungen ohne Dokument), Nachzahlungen aus Bescheiden und die
jeweils nächste Vorauszahlung. Keine Verträge/Abos, Kündigungsfristen, Garantien oder Wiedervorlagen.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app import notices
from app.models import Contract, Invoice, Notice

VERSION = 1
MAX_DAYS = 366


def _iban(value: str | None) -> str | None:
    value = (value or "").replace(" ", "").upper()
    return " ".join(value[i:i + 4] for i in range(0, len(value), 4)) or None


def _money(value: float | None) -> float | None:
    return round(float(value), 2) if value is not None else None


def due_items(session: Session, today: date, days: int = 60, undated: bool = False) -> list[dict]:
    """Anstehende Zahlungen bis heute + `days`, überfällige Rechnungen immer – sortiert nach Fälligkeit.
    Mit `undated` zusätzlich offene Rechnungen ohne Fälligkeit (`faellig: null`, am Ende der Liste)."""
    days = max(0, min(int(days), MAX_DAYS))
    until = today + timedelta(days=days)
    items: list[dict] = []

    query = select(Invoice).where(Invoice.status == "open")
    if not undated:
        query = query.where(Invoice.due_date.is_not(None))
    for inv in session.scalars(query.options(selectinload(Invoice.document))):
        if inv.due_date is not None and inv.due_date > until:
            continue
        doc = inv.document
        items.append({
            "key": f"invoice:{inv.id}",
            "art": "rechnung",
            "titel": inv.title,
            "empfaenger": inv.issuer or (doc.correspondent if doc else None),
            "betrag": _money(inv.open_amount),
            "faellig": inv.due_date.isoformat() if inv.due_date else None,
            "ueberfaellig": bool(inv.due_date and inv.due_date < today),
            "zahlungsart": inv.payment_method if inv.payment_method in ("transfer", "debit", "other") else "other",
            "iban": _iban(inv.iban),
            "rechnungsnr": inv.invoice_number or None,
            "teilbezahlt": bool(inv.paid_amount),
            "ohne_dokument": inv.document_id is None,
            "link": inv.url,
        })

    latest: dict[int, Notice] = {}
    for n in session.scalars(select(Notice).options(selectinload(Notice.document))):
        title = n.authority or (n.document.title if n.document else "Bescheid")
        if n.balance_kind == "payment" and n.balance_due and today <= n.balance_due <= until:
            items.append({
                "key": f"notice:{n.id}:due", "art": "nachzahlung", "titel": title,
                "empfaenger": n.authority or (n.document.correspondent if n.document else None),
                "betrag": _money(n.balance_amount), "faellig": n.balance_due.isoformat(), "ueberfaellig": False,
                "zahlungsart": "transfer", "iban": None, "rechnungsnr": n.reference or None, "teilbezahlt": False,
                "ohne_dokument": False, "link": f"/documents/{n.document_id}",
            })
        if n.contract_id and n.prepayment_amount:
            current = latest.get(n.contract_id)
            key = n.prepayment_from or n.notice_date or date.min
            if current is None or key > (current.prepayment_from or current.notice_date or date.min):
                latest[n.contract_id] = n
    for contract_id, n in latest.items():
        c = session.get(Contract, contract_id)
        if c is None or c.status != "active":
            continue
        for day in notices.next_dates(n, today, count=1):
            if day > until:
                continue
            items.append({
                "key": f"notice:{n.id}:prepay:{day.isoformat()}", "art": "vorauszahlung", "titel": c.label,
                "empfaenger": n.authority or c.payee or c.provider or None, "betrag": _money(n.prepayment_amount),
                "faellig": day.isoformat(), "ueberfaellig": False, "zahlungsart": "transfer", "iban": None,
                "rechnungsnr": n.reference or None, "teilbezahlt": False, "ohne_dokument": False,  # beruht auf dem Bescheid
                "link": f"/contracts/{c.id}",
            })

    items.sort(key=lambda i: (i["faellig"] is None, i["faellig"] or "", i["key"]))
    return items


def due_payload(session: Session, today: date, days: int, timezone: str, undated: bool = False) -> dict:
    stand = datetime.now(ZoneInfo(timezone)).replace(microsecond=0).isoformat()
    return {"version": VERSION, "stand": stand, "posten": due_items(session, today, days, undated)}


# --------------------------------------------------------------------------- Verträge, Abos, Zahlungspflichten


def contract_items(session: Session, today: date) -> list[dict]:
    """Laufende Verträge, Abos und Zahlungspflichten aus Bescheiden – gekündigte, solange sie laut Kündigungs-
    bestätigung noch laufen (wie bei den monatlichen Fixkosten). Beendete nicht. Sortiert nach Name."""
    from app import deadlines, recurring, reserves

    series: dict[int, list] = {}
    for s in recurring.stored(session):
        if s.contract_id:
            series.setdefault(s.contract_id, []).append(s)
    items = []
    for c in session.scalars(select(Contract).where(Contract.status.in_(("active", "cancelled")))):
        if c.status == "cancelled" and not (c.cancel_effective and c.cancel_effective >= today):
            continue
        if c.is_notice and c.status != "active":
            continue
        if (end := reserves.contract_end(c, today)) is not None and end < today:
            continue  # endet automatisch und ist schon vorbei
        current = max(series.get(c.id, []), key=lambda x: x.last_date, default=None)  # die aktuelle Serie zählt
        amount, interval, next_payment = c.payment, c.interval, current.next_date if current else None
        kuendigen_bis = laufzeit_ende = endet = None
        anytime = False
        if c.is_notice:
            latest = next((n for n in notices.notices_of(session, c.id) if n.prepayment_amount), None)
            if latest is not None:
                amount, interval = latest.prepayment_amount, latest.prepayment_interval or 3
                upcoming = notices.next_dates(latest, today, count=1)
                next_payment = upcoming[0] if upcoming else next_payment
        else:
            d = deadlines.compute(deadlines.terms_from_contract(c), today)
            laufzeit_ende, anytime = d.term_end, bool(d.anytime)
            if c.status == "cancelled":
                endet = c.cancel_effective
                laufzeit_ende = c.cancel_effective or laufzeit_ende
            else:
                kuendigen_bis = d.cancel_by
                if c.renewal_mode == "none":
                    endet = c.end_date or d.term_end
        monthly = round(amount / interval, 2) if amount is not None and interval else c.monthly_cost
        items.append({
            "key": f"contract:{c.id}",
            "art": "bescheid" if c.is_notice else ("vertrag" if c.document_id else "abo"),
            "name": c.label,
            "anbieter": c.provider or None,
            "vertragsnr": c.contract_number or None,
            "empfaenger": c.payee or (current.payee if current else None) or c.provider or None,
            "status": c.status,
            "betrag": _money(amount),
            "intervall_monate": interval if interval in (1, 3, 6, 12) else 1,
            "monatlich": _money(monthly),
            "naechste_zahlung": next_payment.isoformat() if next_payment else None,
            "kuendigen_bis": kuendigen_bis.isoformat() if kuendigen_bis else None,
            "laufzeit_ende": laufzeit_ende.isoformat() if laufzeit_ende else None,
            "endet": endet.isoformat() if endet else None,
            "jederzeit_kuendbar": anytime,
            "ohne_dokument": c.document_id is None,
            "link": c.url,
        })
    items.sort(key=lambda i: (i["name"].lower(), i["key"]))
    return items


def contracts_payload(session: Session, today: date, timezone: str) -> dict:
    stand = datetime.now(ZoneInfo(timezone)).replace(microsecond=0).isoformat()
    return {"version": VERSION, "stand": stand, "vertraege": contract_items(session, today)}
