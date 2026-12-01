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


def due_items(session: Session, today: date, days: int = 60) -> list[dict]:
    """Anstehende Zahlungen bis heute + `days`, überfällige Rechnungen immer – sortiert nach Fälligkeit."""
    days = max(0, min(int(days), MAX_DAYS))
    until = today + timedelta(days=days)
    items: list[dict] = []

    invoices = session.scalars(select(Invoice).where(Invoice.status == "open", Invoice.due_date.is_not(None))
                               .options(selectinload(Invoice.document)))
    for inv in invoices:
        if inv.due_date > until:
            continue
        doc = inv.document
        items.append({
            "key": f"invoice:{inv.id}",
            "art": "rechnung",
            "titel": inv.title,
            "empfaenger": inv.issuer or (doc.correspondent if doc else None),
            "betrag": _money(inv.open_amount),
            "faellig": inv.due_date.isoformat(),
            "ueberfaellig": inv.due_date < today,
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

    items.sort(key=lambda i: (i["faellig"], i["key"]))
    return items


def due_payload(session: Session, today: date, days: int, timezone: str) -> dict:
    stand = datetime.now(ZoneInfo(timezone)).replace(microsecond=0).isoformat()
    return {"version": VERSION, "stand": stand, "posten": due_items(session, today, days)}
