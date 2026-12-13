"""Rechnungen: Liste, Rechnungen ohne Dokument, Zahlungsabgleich, Mahnungen und Garantien.

Aus app/main.py ausgelagert; `register` hängt die Seiten an die App. Gemeinsame Helfer aus
`create_app` (z.B. render, today, settings) kommen über `ctx`."""

import json
from datetime import date, timedelta
from urllib.parse import quote, urlencode

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import dunning, mqtt, payments, pipeline, receipts, recurring
from app.db import get_session
from app.firefly import FireflyError, Transaction
from app.models import Document, Invoice, PaymentMatch, Warranty
from app.worker import make_firefly
from app.main import request_worker


def register(app, ctx):
    ensure_indexed = ctx.ensure_indexed
    firefly_cache = ctx.firefly_cache
    render = ctx.render
    settings = ctx.settings
    today = ctx.today

    @app.get("/invoices", response_class=HTMLResponse)
    def invoices(request: Request, status: str = "open", doc: str = "", absender: str = "", von: str = "", bis: str = "",
                 msg: str = "", session: Session = Depends(get_session)):
        query = select(Invoice).order_by(Invoice.due_date.asc().nulls_last())
        if status in ("open", "paid"):
            query = query.where(Invoice.status == status)
        doc = doc if doc in ("none", "with") else ""
        if doc == "none":  # nur Rechnungen ohne Dokument (nur im Companion)
            query = query.where(Invoice.document_id.is_(None))
        elif doc == "with":
            query = query.where(Invoice.document_id.is_not(None))
        virtual_count = session.scalar(select(func.count()).select_from(Invoice).where(Invoice.document_id.is_(None))) or 0
        # zugeordnete Zahlungen je Rechnung (mehrere = Teilzahlungen)
        parts: dict[int, list] = {}
        for m in session.scalars(select(PaymentMatch).where(PaymentMatch.state == "accepted").order_by(PaymentMatch.tx_date)):
            parts.setdefault(m.invoice_id, []).append(m)
        with_parts = {inv_id for inv_id, ms in parts.items() if len(ms) > 1} | set(session.scalars(
            select(Invoice.id).where(Invoice.paid_amount.is_not(None))))
        rows = session.scalars(query).all()
        reminders = dunning.pending(session)
        refund_hits = list(session.scalars(select(Invoice).where(Invoice.refund_suggestion.is_not(None))))
        if status == "partial":
            rows = [i for i in rows if i.id in with_parts]
        # Filter: Absender (alle Wörter in Aussteller, Korrespondent oder Titel) und Datum (Rechnungsdatum, sonst Fälligkeit)
        words = absender.lower().split()
        try:
            start = pipeline.coerce("date", von or None)
            end = pipeline.coerce("date", bis or None)
        except ValueError:
            start = end = None
        if words or start or end:
            def keep(i: Invoice) -> bool:
                hay = " ".join(x for x in (i.issuer, i.document.correspondent if i.document else None,
                                           i.document.title if i.document else None) if x).lower()
                day = invoice_day(i)
                return (all(w in hay for w in words) and (not start or (day is not None and day >= start))
                        and (not end or (day is not None and day <= end)))
            rows = [i for i in rows if keep(i)]
        filters = {k: v for k, v in {"doc": doc, "absender": absender.strip(), "von": von, "bis": bis}.items() if v}
        issuers = sorted({i.issuer for i in session.scalars(select(Invoice)) if i.issuer}, key=str.lower)
        return render(
            request, "invoices.html", invoices=rows, status=status, doc=doc, virtual_count=virtual_count, parts=parts,
            absender=absender.strip(), von=von, bis=bis, filters=filters, issuers=issuers, invoice_day=invoice_day,
            back_url="/invoices?" + urlencode([(k, v) for k, v in request.query_params.multi_items() if k != "msg"]),
            with_parts=with_parts, reminders=reminders,
            refund_hits=refund_hits,
            invoice_choices=sorted(session.scalars(select(Invoice)),  # für Mahnungen (auch ohne Dokument)
                                   key=lambda i: (i.status != "open", i.title.lower(), i.due_date or date.max)),
            matches=payments.suggestions(session), msg=msg, SOURCE_LABELS=pipeline.SOURCE_LABELS,
            firefly_enabled=settings.firefly_enabled,
        )

    def invoice_day(i: Invoice) -> date | None:
        """Datum einer Rechnung für Filter und Sortierung: Rechnungsdatum, sonst Fälligkeit, sonst Dokumentdatum."""
        return i.invoice_date or i.due_date or (i.document.created if i.document else None)

    @app.post("/invoices-bulk")
    async def invoices_bulk(request: Request, session: Session = Depends(get_session)):
        """Angehakte Rechnungen gesammelt als bezahlt markieren (Datum wählbar) oder wieder öffnen.
        Bei Rechnungen mit Dokument wird der Status für Paperless nur vorgemerkt."""
        form = await request.form()
        back = safe_back(str(form.get("back") or ""), "/invoices")
        ids = [int(i) for i in form.getlist("id") if str(i).isdigit()]
        rows = list(session.scalars(select(Invoice).where(Invoice.id.in_(ids or [-1]))))
        op, mode = str(form.get("op") or ""), str(form.get("when") or "due")
        count = 0
        if op == "paid":
            try:
                fixed = pipeline.coerce("date", form.get("paid_date") or None)
            except ValueError:
                fixed = None
            if mode == "date" and fixed is None:
                return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg={quote('Bitte ein Datum wählen')}",
                                        status_code=303)
            for inv in rows:
                if inv.status == "paid":
                    continue
                day = fixed if mode == "date" else today() if mode == "today" else (inv.due_date or inv.invoice_date or today())
                mqtt.set_paid(inv, day)
                count += 1
            msg = f"{count} Rechnung{'en' if count != 1 else ''} als bezahlt markiert" + (
                " – bei Rechnungen mit Dokument für Paperless vorgemerkt" if any(i.document_id for i in rows) else "")
        elif op == "open":
            for inv in rows:
                if inv.status != "paid":
                    continue
                inv.status, inv.paid_on = "open", None
                if inv.document is not None:
                    inv.document.writeback_pending = True
                    pipeline.set_source(inv.document, "status", "manual", confirmed=True)
                    pipeline.clear_source(inv.document, "paid_on")
                count += 1
            msg = f"{count} Rechnung{'en' if count != 1 else ''} wieder offen"
        else:
            msg = "Nichts angehakt" if not rows else "Unbekannte Aktion"
        if count:
            request_worker(app)
        return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg={quote(msg)}", status_code=303)

    # ------------------------------------------------------------------ Rechnungen ohne Dokument

    def invoice_from_form(session: Session, inv: Invoice, form) -> str | None:
        """Felder einer Rechnung ohne Dokument aus dem Formular übernehmen. Gibt eine Fehlermeldung zurück."""
        issuer = str(form.get("issuer") or "").strip()
        if not issuer:
            return "Bitte einen Empfänger eintragen"
        try:
            amount = pipeline.coerce("float", form.get("amount") or None)
            due = pipeline.coerce("date", form.get("due_date") or None)
            invoice_date = pipeline.coerce("date", form.get("invoice_date") or None)
        except ValueError:
            return "Betrag oder Datum ungültig"
        if amount is not None and amount <= 0:
            return "Der Betrag muss größer als 0 sein"
        inv.issuer, inv.amount, inv.due_date, inv.invoice_date = issuer, amount, due, invoice_date or inv.invoice_date
        method = str(form.get("payment_method") or "transfer")
        inv.payment_method = method if method in ("transfer", "debit", "other") else "transfer"
        inv.iban = str(form.get("iban") or "").replace(" ", "").upper() or None
        inv.invoice_number = str(form.get("invoice_number") or "").strip() or None
        inv.notes = str(form.get("notes") or "").strip() or None
        if inv.status == "open" and inv.paid_amount is not None:
            payments.recompute(session, inv)
        return None

    @app.get("/invoices/new", response_class=HTMLResponse)
    def invoice_new_form(request: Request, msg: str = ""):
        return render(request, "invoice.html", inv=None, msg=msg)

    @app.post("/invoices/new")
    async def invoice_new(request: Request, session: Session = Depends(get_session)):
        """Rechnung ohne Dokument anlegen – nur im Companion, nichts geht nach Paperless."""
        form = await request.form()
        inv = Invoice(document_id=None, status="open", invoice_date=today())
        if problem := invoice_from_form(session, inv, form):
            return RedirectResponse(f"/invoices/new?msg={quote(problem)}", status_code=303)
        session.add(inv)
        session.flush()
        msg = "Rechnung ohne Dokument angelegt – sie erscheint in der Liste, in der Übersicht und im Zahlungsabgleich"
        return RedirectResponse(f"/invoices/{inv.id}?msg={quote(msg)}", status_code=303)

    @app.get("/invoices/{invoice_id}", response_class=HTMLResponse)
    def invoice_detail(request: Request, invoice_id: int, msg: str = "", q: str | None = None, amount: str = "",
                       session: Session = Depends(get_session)):
        """Rechnung ohne Dokument: bearbeiten, Zahlungen (auch Teilzahlungen) und Vorschläge, Buchung in Firefly suchen."""
        inv = session.get(Invoice, invoice_id)
        if inv is None:
            raise HTTPException(404)
        if inv.document_id:
            return RedirectResponse(f"/documents/{inv.document_id}", status_code=303)
        paid = payments.partial_payments(session, inv)
        suggested = list(session.scalars(select(PaymentMatch).where(PaymentMatch.invoice_id == inv.id,
                                                                    PaymentMatch.state == "suggested")))
        hits, error = [], ""
        if q is not None and settings.firefly_enabled:
            try:
                value = pipeline.coerce("float", amount or None)
            except ValueError:
                value = None
            client = make_firefly(settings)
            try:
                history = firefly_cache.withdrawals(client, today() - timedelta(days=settings.recurring_lookback_days), today())
                taken = payments.used_elsewhere(session, exclude_doc=payments.owner_key(inv))
                hits = [t for t in recurring.search_bookings(history, q, value) if t.journal_id not in taken][:50]
            except FireflyError as exc:
                error = f"Firefly nicht erreichbar: {exc}"
            finally:
                client.close()
        defaults = {"q": inv.issuer or "", "amount": f"{inv.open_amount:.2f}".replace(".", ",") if inv.open_amount else ""}
        return render(request, "invoice.html", inv=inv, msg=msg, paid=paid, suggested=suggested, hits=hits, error=error,
                      q=q, amount=amount, defaults=defaults, searched=q is not None, firefly_enabled=settings.firefly_enabled,
                      tx_json=lambda t: json.dumps({"id": t.journal_id, "g": t.group_id, "d": t.date.isoformat(), "a": t.amount,
                                                    "c": t.counterparty, "t": t.description}))

    @app.post("/invoices/{invoice_id}")
    async def invoice_save(request: Request, invoice_id: int, session: Session = Depends(get_session)):
        inv = session.get(Invoice, invoice_id)
        if inv is None or inv.document_id:
            raise HTTPException(404)
        form = await request.form()
        if form.get("action") == "delete":
            label = inv.title
            session.delete(inv)
            receipts.sync_payments(session)  # zugeordnete Buchungen sind auf der Belegseite wieder offen
            return RedirectResponse(f"/invoices?msg={quote(f'Rechnung „{label}“ gelöscht')}", status_code=303)
        if problem := invoice_from_form(session, inv, form):
            return RedirectResponse(f"/invoices/{inv.id}?msg={quote(problem)}", status_code=303)
        return RedirectResponse(f"/invoices/{inv.id}?msg={quote('Gespeichert')}", status_code=303)

    @app.post("/invoices/{invoice_id}/payment")
    async def invoice_payment(request: Request, invoice_id: int, session: Session = Depends(get_session)):
        """Gesuchte Firefly-Buchung als Zahlung bzw. Teilzahlung zuordnen oder eine Zahlung wieder lösen."""
        inv = session.get(Invoice, invoice_id)
        if inv is None:
            raise HTTPException(404)
        form = await request.form()
        if remove := str(form.get("remove") or ""):
            msg = "Zahlung gelöst" if payments.remove_from_invoice(session, inv, remove) else "Zahlung nicht gefunden"
        else:
            try:
                d = json.loads(str(form.get("tx") or ""))
                tx = Transaction(journal_id=str(d["id"]), group_id=str(d.get("g") or ""), date=date.fromisoformat(d["d"]),
                                 amount=float(d["a"]), counterparty=str(d.get("c") or ""), iban=None,
                                 description=str(d.get("t") or ""), text=str(d.get("t") or ""))
            except (ValueError, KeyError, TypeError):
                return RedirectResponse(f"{inv.url}?msg={quote('Buchung nicht lesbar')}", status_code=303)
            msg = "Buchung " + payments.assign_to_invoice(session, inv, tx, partial=form.get("partial") == "1")
        receipts.sync_payments(session)
        return RedirectResponse(f"{inv.url}?msg={quote(msg)}", status_code=303)

    @app.post("/invoices/{invoice_id}/refund")
    async def invoice_refund(request: Request, invoice_id: int, session: Session = Depends(get_session)):
        """Rückerstattung an einer Rechnung (auch ohne Dokument): Vorschlag übernehmen/verwerfen, von Hand eintragen, entfernen."""
        inv = session.get(Invoice, invoice_id)
        if inv is None:
            raise HTTPException(404)
        form = await request.form()
        action = str(form.get("action") or "")
        if action == "accept-suggestion" and inv.refund_suggestion:
            msg = "Gefundene Rückerstattung übernommen – " + payments.accept_refund_suggestion(inv)
        elif action == "reject-suggestion":
            payments.reject_refund_suggestion(inv)
            msg = "Vorschlag verworfen – dieser Geldeingang wird nicht wieder vorgeschlagen"
        elif action == "clear":
            payments.clear_refund(inv)
            msg = "Rückerstattung entfernt"
        elif action == "manual":
            try:
                amount = pipeline.coerce("float", str(form.get("amount") or ""))
                day = pipeline.coerce("date", str(form.get("date") or ""))
            except ValueError:
                amount = day = None
            if not amount or day is None:
                msg = "Bitte Betrag und Datum der Rückerstattung angeben"
            else:
                result = payments.set_refund(inv, amount, day)
                msg = f"Rückerstattung {amount:.2f} € vom {day:%d.%m.%Y} gespeichert – {result}".replace(".", ",", 1)
        else:
            msg = "Unbekannte Aktion"
        target = safe_back(str(form.get("back") or ""), inv.url)
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(msg)}#refund", status_code=303)

    @app.post("/reminders/{doc_id}")
    def reminder_action(doc_id: int, action: str = Form("apply"), invoice_doc: str = Form(""), invoice_id: str = Form(""),
                        day: str = Form(""),
                        due: str = Form(""), fee: str = Form(""), take_due: str = Form(""), link: str = Form(""),
                        session: Session = Depends(get_session)):
        """Mahnung der Rechnung zuordnen (nur im Companion) oder ausblenden."""
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        if action == "dismiss":
            dunning.dismiss(doc)
            return RedirectResponse(f"/invoices?msg={quote('Ausgeblendet')}#mahnungen", status_code=303)
        wanted = invoice_id.strip().lstrip("#") or invoice_doc  # Paperless-ID hat Vorrang vor der Auswahl
        if wanted.startswith("inv:") and wanted[4:].isdigit():
            target = session.get(Invoice, int(wanted[4:]))  # Rechnung ohne Dokument
        else:
            if wanted.isdigit() and (problem := ensure_indexed(session, int(wanted))):
                return RedirectResponse(f"/invoices?msg={quote(problem)}#mahnungen", status_code=303)
            target = session.get(Document, int(wanted)) if wanted.isdigit() else None
        if target is None:
            return RedirectResponse(f"/invoices?msg={quote('Bitte die Rechnung auswählen oder ihre Paperless-ID eingeben')}#mahnungen",
                                    status_code=303)
        if isinstance(target, Document) and target.invoice is None:
            msg = (f"#{target.id} „{target.title}“ ist im Companion (noch) keine Rechnung – bitte erst öffnen, bei „Art“ "
                   "Rechnung wählen und bestätigen")
            return RedirectResponse(f"/invoices?msg={quote(msg)}#mahnungen", status_code=303)
        try:
            day_d, due_d = pipeline.coerce("date", day or None), pipeline.coerce("date", due or None)
            fee_v = pipeline.coerce("float", fee or None)
        except ValueError:
            return RedirectResponse(f"/invoices?msg={quote('Datum oder Gebühr ungültig')}#mahnungen", status_code=303)
        notes = dunning.apply(session, doc, target, day_d, due_d, fee_v, take_due=bool(take_due), link=bool(link),
                              settings=settings, today=today())
        inv = target if isinstance(target, Invoice) else target.invoice
        msg = f"Mahnung der Rechnung „{inv.issuer or inv.title}“ zugeordnet" + (f" – {notes}" if notes else "")
        return RedirectResponse(f"/invoices?msg={quote(msg)}", status_code=303)

    @app.post("/payments/run")
    def payments_run(session: Session = Depends(get_session)):
        client = make_firefly(settings)
        if client is None:
            return RedirectResponse(f"/invoices?msg={quote('Firefly III ist nicht konfiguriert')}", status_code=303)
        try:
            counts = payments.run(session, client, settings, today())
            if not counts["open"] and not counts["pending"]:
                msg = "Keine offenen Rechnungen – nichts abzugleichen"
            elif not counts["open"]:
                msg = f"{counts['transactions']} Abbuchungen für {counts['pending']} Rechnungen in der Inbox geprüft"
            elif not counts["open_with_amount"]:
                msg = f"{counts['open']} offene Rechnungen, aber keine mit Betrag – ohne Betrag kann nichts zugeordnet werden"
            else:
                msg = (f"{counts['transactions']} Abbuchungen für {counts['open_with_amount']} offene Rechnungen geprüft: "
                       f"{counts['suggested']} Vorschläge, {counts['accepted']} automatisch als bezahlt markiert")
            if counts["pending_found"]:
                msg += f" · {counts['pending_found']} Zahlungen für Rechnungen in der Inbox vorbelegt"
            if counts.get("invoice_refunds"):
                msg += f" · {counts['invoice_refunds']} mögliche Rückerstattungen gefunden"
        except FireflyError as exc:
            msg = f"Fehler beim Abgleich: {exc}"
        finally:
            client.close()
        return RedirectResponse(f"/invoices?msg={quote(msg)}", status_code=303)

    @app.post("/payments/{match_id}/{decision}")
    def payments_decide(match_id: int, decision: str, back: str = Form(""), session: Session = Depends(get_session)):
        if decision == "accept":
            found = payments.accept(session, match_id)
        elif decision == "reject":
            found = payments.reject(session, match_id)
        else:
            raise HTTPException(404)
        if found is None:
            raise HTTPException(404)
        request_worker(app)
        target = back if back.startswith("/") and not back.startswith("//") else "/invoices"
        msg = ("Teilzahlung übernommen" if found.reasons.startswith(payments.PARTIAL_REASON) else "Zahlung übernommen") \
            if decision == "accept" else "Vorschlag abgelehnt – wird nicht wieder vorgeschlagen"
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(msg)}", status_code=303)

    def safe_back(back: str, default: str) -> str:
        return back if back.startswith("/") and not back.startswith("//") else default

    @app.post("/invoices/{invoice_id}/paid")
    def invoice_paid(invoice_id: int, back: str = Form(""), session: Session = Depends(get_session)):
        inv = session.get(Invoice, invoice_id)
        if inv is None:
            raise HTTPException(404)
        mqtt.set_paid(inv, today())  # dieselbe Aktion wie „bezahlt“ aus Home Assistant
        request_worker(app)
        return RedirectResponse(safe_back(back, "/invoices"), status_code=303)

    @app.post("/invoices/{invoice_id}/open")
    def invoice_open(invoice_id: int, back: str = Form(""), session: Session = Depends(get_session)):
        inv = session.get(Invoice, invoice_id)
        if inv is None:
            raise HTTPException(404)
        inv.status, inv.paid_on = "open", None
        if inv.document is not None:
            inv.document.writeback_pending = True
            pipeline.set_source(inv.document, "status", "manual", confirmed=True)
            pipeline.clear_source(inv.document, "paid_on")
        else:
            payments.recompute(session, inv)  # Rest nach Teilzahlungen
            inv.status, inv.paid_on = "open", None
        request_worker(app)
        return RedirectResponse(safe_back(back, "/invoices?status=paid"), status_code=303)

    @app.get("/warranties", response_class=HTMLResponse)
    def warranties(request: Request, session: Session = Depends(get_session)):
        rows = sorted(session.scalars(select(Warranty)).all(), key=lambda w: w.expires_on or date.max)
        return render(request, "warranties.html", rows=rows)
