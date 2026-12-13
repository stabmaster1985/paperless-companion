"""Belege, Erstattungen und Vorgänge.

Aus app/main.py ausgelagert; `register` hängt die Seiten an die App. Gemeinsame Helfer aus
`create_app` (z.B. render, today, settings) kommen über `ctx`."""

from datetime import datetime
from urllib.parse import quote

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cases, payments, pipeline, receipts, reimbursements, selection
from app.db import get_session
from app.firefly import FireflyError
from app.models import Case, CaseDocument, CaseEntry, Document, ReceiptCheck
from app.paperless import PaperlessError
from app.worker import make_firefly, make_paperless


def register(app, ctx):
    add_to_case = ctx.add_to_case
    ensure_indexed = ctx.ensure_indexed
    firefly_cache = ctx.firefly_cache
    render = ctx.render
    settings = ctx.settings
    today = ctx.today

    # ------------------------------------------------------------------ Vorgänge

    @app.get("/cases", response_class=HTMLResponse)
    def cases_page(request: Request, status: str = "open", session: Session = Depends(get_session)):
        query = select(Case).order_by(Case.follow_up.asc().nulls_last(), Case.created_at.desc())
        if status in ("open", "closed"):
            query = query.where(Case.status == status)
        return render(request, "cases.html", cases=session.scalars(query).all(), status=status)

    @app.post("/cases")
    def case_create(
        title: str = Form(...), document_id: str = Form(""), follow_up: str = Form(""),
        session: Session = Depends(get_session),
    ):
        case = Case(title=title.strip() or "Neuer Vorgang", follow_up=pipeline.coerce("date", follow_up))
        session.add(case)
        session.flush()
        if document_id.strip().isdigit():
            add_to_case(session, case, int(document_id))
        return RedirectResponse(f"/cases/{case.id}", status_code=303)

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    def case_detail(request: Request, case_id: int, q: str = "", msg: str = "", session: Session = Depends(get_session)):
        case = session.get(Case, case_id)
        if case is None:
            raise HTTPException(404, "Vorgang nicht gefunden")
        linked = {link.document_id for link in case.links}
        results = [d for d in cases.search_documents(session, q) if d.id not in linked] if q.strip() else []
        return render(
            request, "case.html", case=case, timeline=cases.timeline(case), q=q, results=results, msg=msg,
            link_suggestions=cases.link_suggestions(session, case), settings=settings,
        )

    @app.post("/cases/{case_id}/update")
    def case_update(
        case_id: int, title: str = Form(...), follow_up: str = Form(""), follow_up_note: str = Form(""),
        session: Session = Depends(get_session),
    ):
        case = session.get(Case, case_id)
        if case is None:
            raise HTTPException(404)
        case.title = title.strip() or case.title
        case.follow_up = pipeline.coerce("date", follow_up)
        case.follow_up_note = follow_up_note.strip() or None
        return RedirectResponse(f"/cases/{case_id}", status_code=303)

    @app.post("/cases/{case_id}/status")
    def case_status(case_id: int, status: str = Form(...), session: Session = Depends(get_session)):
        case = session.get(Case, case_id)
        if case is None or status not in ("open", "closed"):
            raise HTTPException(404)
        case.status = status
        case.closed_at = datetime.now() if status == "closed" else None
        return RedirectResponse(f"/cases/{case_id}", status_code=303)

    @app.post("/cases/{case_id}/delete")
    def case_delete(case_id: int, session: Session = Depends(get_session)):
        if case := session.get(Case, case_id):
            session.delete(case)
        return RedirectResponse("/cases", status_code=303)

    @app.post("/cases/{case_id}/documents")
    def case_add_document(case_id: int, document_id: int = Form(...), back: str = Form(""), session: Session = Depends(get_session)):
        case = session.get(Case, case_id)
        if case is None:
            raise HTTPException(404)
        msg = add_to_case(session, case, document_id)
        target = back if back.startswith("/") else f"/cases/{case_id}"
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(msg)}" if msg else target, status_code=303)

    @app.post("/cases/{case_id}/documents/{doc_id}/remove")
    def case_remove_document(case_id: int, doc_id: int, session: Session = Depends(get_session)):
        if link := session.get(CaseDocument, (case_id, doc_id)):
            session.delete(link)
        return RedirectResponse(f"/cases/{case_id}", status_code=303)

    @app.post("/cases/{case_id}/entries")
    def case_add_entry(case_id: int, text: str = Form(...), entry_date: str = Form(""), session: Session = Depends(get_session)):
        case = session.get(Case, case_id)
        if case is None:
            raise HTTPException(404)
        if text.strip():
            session.add(CaseEntry(case_id=case_id, text=text.strip(), date=pipeline.coerce("date", entry_date) or today()))
        return RedirectResponse(f"/cases/{case_id}", status_code=303)

    @app.post("/cases/{case_id}/entries/{entry_id}/delete")
    def case_delete_entry(case_id: int, entry_id: int, session: Session = Depends(get_session)):
        entry = session.get(CaseEntry, entry_id)
        if entry is not None and entry.case_id == case_id:
            session.delete(entry)
        return RedirectResponse(f"/cases/{case_id}", status_code=303)

    # ------------------------------------------------------------------ Für Paperless (nur mit Zustimmung)

    # ------------------------------------------------------------------ Belege (Buchungen ohne Beleg)

    @app.get("/reimbursements", response_class=HTMLResponse)
    def reimbursements_page(request: Request, msg: str = "", show: str = "open", session: Session = Depends(get_session)):
        data = reimbursements.overview(session, settings)
        items = data["items"] if show == "all" else [i for i in data["items"] if i.status != "received" or i.document.review_state == "pending"]
        return render(request, "reimbursements.html", msg=msg, show=show, shown=items, settings=settings,
                      STATUS=reimbursements.STATUS, **data)

    @app.post("/reimbursements/run")
    def reimbursements_run(session: Session = Depends(get_session)):
        client = make_firefly(settings)
        if client is None:
            return RedirectResponse(f"/reimbursements?msg={quote('Firefly III ist nicht eingerichtet')}", status_code=303)
        try:
            found = reimbursements.run(session, client, settings, today())
            msg = (f"{found} {'Geldeingang' if found == 1 else 'Geldeingänge'} gefunden – bitte prüfen" if found
                   else "Keine neuen passenden Geldeingänge gefunden")
        except FireflyError as exc:
            msg = f"Firefly nicht erreichbar: {exc}"
        finally:
            client.close()
        return RedirectResponse(f"/reimbursements?msg={quote(msg)}", status_code=303)

    @app.post("/reimbursements/{doc_id}/{action}")
    def reimbursement_action(doc_id: int, action: str, back: str = Form(""), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        rec = doc.reimbursement if doc else None
        if rec is None or action not in ("accept", "reject", "received", "open"):
            raise HTTPException(404)
        if action == "accept":
            reimbursements.accept(rec)
            msg = "Geldeingang bestätigt – Erstattung erhalten"
        elif action == "reject":
            reimbursements.reject(rec)
            msg = "Zuordnung gelöst – dieser Geldeingang wird nicht wieder vorgeschlagen"
        elif action == "received":
            rec.status, rec.received_on = "received", rec.received_on or today()
            msg = "Als erhalten markiert"
        else:
            rec.status, rec.received_on = "open", None
            msg = "Wieder als „Geld erwartet“ markiert"
        target = back if back.startswith("/") else "/reimbursements"
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(msg)}", status_code=303)

    @app.get("/receipts", response_class=HTMLResponse)
    def receipts_page(request: Request, state: str = "open", msg: str = "", sort: str = "date",
                      session: Session = Depends(get_session)):
        receipts.sync_payments(session)  # an Rechnungen übernommene Zahlungen sofort berücksichtigen
        session.flush()
        order = ReceiptCheck.amount.desc() if sort == "amount" else ReceiptCheck.tx_date.desc()
        query = select(ReceiptCheck).order_by(order, ReceiptCheck.tx_date.desc())
        if state == "open":
            query = query.where(ReceiptCheck.state.in_(("missing", "candidate")))
        elif state in receipts.STATES:
            query = query.where(ReceiptCheck.state == state)
        rows = session.scalars(query).all()
        # Angaben aus Firefly (Kategorie, Konto …) für ältere Einträge aus dem Suchspeicher ergänzen – bis zum nächsten Abgleich
        if (cached := (firefly_cache.data.get("withdrawals") or {}).get("txs")) and any(
                r.account is None and r.category is None and not r.tags for r in rows):
            by_id = {t.journal_id: t for t in cached}
            for r in rows:
                if r.account is None and r.category is None and not r.tags and (t := by_id.get(r.tx_id)):
                    receipts.store_details(r, t)
        titles = {d.id: d.title for d in session.scalars(select(Document).where(
            Document.id.in_([r.document_id for r in rows if r.document_id] or [-1])))}
        fixed = receipts.fixed_documents(session)
        # Rechnungen hinter zugeordneten Buchungen: Zahlungsstand und welche Buchungen dort schon zählen
        invoices = {}
        for d in session.scalars(select(Document).where(Document.id.in_(
                [r.document_id for r in rows if r.document_id and r.state == "linked"] or [-1]))):
            if d.invoice is not None:
                paid_tx = {m.tx_id for m in payments.partial_payments(session, d.invoice)}
                invoices[d.id] = {"inv": d.invoice, "paid_tx": paid_tx, "pending": d.review_state == "pending",
                                  "suggested_tx": (payments.payment_for(session, d) or {}).get("tx_id")}
        return render(request, "receipts.html", rows=rows, state=state, msg=msg, STATES=receipts.STATES, sort=sort,
                      invoices=invoices,
                      totals=receipts.linked_totals(session),
                      overview=receipts.overview(session), ignored=receipts.ignored_counterparties(session),
                      titles=titles, settings=settings, fixed=fixed, party_key=receipts.party_key,
                      has_fixed=lambda r: receipts.has_fixed(fixed, r.counterparty, r.amount),
                      fixed_titles={k: receipts.fixed_label(session, v) for k, v in fixed.items()},
                      correspondents={d.id: d.correspondent for d in session.scalars(select(Document).where(
                          Document.id.in_([r.document_id for r in rows if r.document_id] or [-1])))})

    @app.get("/receipts/{row_id}/search", response_class=HTMLResponse)
    def receipts_search(request: Request, row_id: int, q: str = "", state: str = "open",
                        session: Session = Depends(get_session)):
        """Dokumente für die Buchungskarte suchen (Titel, Absender, ID) – Ergebnis wird in die Karte geladen."""
        row = session.get(ReceiptCheck, row_id)
        if row is None:
            raise HTTPException(404)
        docs = receipts.search_documents(session, row, q)
        remote, problem = [], None
        needle = q.strip().lstrip("#")
        wanted = int(needle) if needle.isdigit() else None
        if (wanted and not any(d.id == wanted for d in docs)) or (not wanted and len(docs) < 3 and len(needle) >= 3):
            # nicht im Companion: direkt in Paperless nachsehen (z.B. ganz neu in der Paperless-Inbox)
            paperless = make_paperless(settings, timeout=15)
            try:
                if wanted:
                    data = paperless.get_document(wanted)
                    remote = [{"id": wanted, "title": data.get("title"), "created": (data.get("created") or "")[:10]}]
                else:
                    known = {d.id for d in docs}
                    remote = [{"id": h["id"], "title": h.get("title"), "created": (h.get("created") or "")[:10]}
                              for h in paperless.search(needle, limit=8) if h["id"] not in known]
            except PaperlessError as exc:
                if wanted and ("404" in str(exc) or "403" in str(exc)):
                    problem = (f"Paperless liefert #{wanted} nicht an den Companion: Entweder gibt es die ID nicht, oder der "
                               "Paperless-Benutzer des Companion darf das Dokument nicht sehen. Neue Dokumente gehören oft nur "
                               "dem Benutzer, der sie hochgeladen hat – in Paperless unter „Berechtigungen“ dem Companion-"
                               "Benutzer „Anzeigen“ geben (siehe Hilfe: paperless_grant_view.py).")
                else:
                    problem = f"Paperless-Suche nicht möglich: {exc}"
            finally:
                paperless.close()
        return render(request, "_receipt_search.html", row=row, docs=docs, remote=remote, problem=problem, q=q,
                      state=state, totals=receipts.linked_totals(session))

    @app.post("/receipts/run")
    def receipts_run(session: Session = Depends(get_session)):
        client = make_firefly(settings)
        if client is None:
            return RedirectResponse(f"/receipts?msg={quote('Firefly ist nicht eingerichtet (Einstellungen → Firefly III)')}", status_code=303)
        try:
            paperless = make_paperless(settings, timeout=30)
            try:
                found = receipts.run(session, client, settings, today(), paperless)
            finally:
                paperless.close()
            msg = (f"{found['checked']} Abbuchungen geprüft: {found['missing']} ohne Beleg, "
                   f"{found['candidate']} mit möglichem Beleg, {found['linked']} zugeordnet")
        except FireflyError as exc:
            msg = f"Firefly nicht erreichbar: {exc}"
        finally:
            client.close()
        return RedirectResponse(f"/receipts?msg={quote(msg)}", status_code=303)

    @app.post("/receipts/{row_id}/pay")
    def receipts_pay(row_id: int, mode: str = Form("full"), state: str = Form("linked"),
                     session: Session = Depends(get_session)):
        """Zugeordnete Buchung auch als Zahlung der Rechnung übernehmen (ganz oder als Teilzahlung)."""
        from app.firefly import Transaction

        row = session.get(ReceiptCheck, row_id)
        doc = session.get(Document, row.document_id) if row and row.document_id else None
        if doc is None or doc.invoice is None:
            raise HTTPException(404)
        tx = Transaction(journal_id=row.tx_id, group_id=row.tx_group_id, date=row.tx_date, amount=row.amount,
                         counterparty=row.counterparty or "", iban=None, description=row.description or "", text="")
        if mode == "partial":
            result, _ = payments.add_partial(session, doc, tx)
        else:
            result, _ = payments.choose(session, doc, tx, take=())
        msg = f"„{doc.title or doc.id}“: Buchung vom {row.tx_date:%d.%m.%Y} {result}"
        return RedirectResponse(f"/receipts?state={quote(state)}&msg={quote(msg)}#tx-{row_id}", status_code=303)

    @app.post("/receipts-bulk")
    async def receipts_bulk(request: Request, session: Session = Depends(get_session)):
        """Angehakte offene Buchungen gesammelt: „kein Beleg nötig“ oder ihre Empfänger künftig ausblenden."""
        form = await request.form()
        op, state = str(form.get("op") or ""), str(form.get("state") or "open")
        ids = [int(i) for i in form.getlist("id") if str(i).isdigit()]
        rows = [r for r in session.scalars(select(ReceiptCheck).where(ReceiptCheck.id.in_(ids or [-1])))
                if r.state in ("missing", "candidate")]
        if not rows:
            msg = "Nichts angehakt"
        elif op == "ignore":
            for r in rows:
                receipts.ignore(r)
            msg = f"{len(rows)} Buchung{'en' if len(rows) != 1 else ''} als „kein Beleg nötig“ markiert"
        elif op == "ignore-counterparty":
            names = sorted({r.counterparty for r in rows if r.counterparty}, key=str.lower)
            known = receipts.ignored_counterparties(session)
            receipts.set_ignored_counterparties(session, [*known, *[n for n in names if n.lower() not in {k.lower() for k in known}]])
            wanted = {n.lower() for n in names}
            hidden = 0
            for other in session.scalars(select(ReceiptCheck).where(ReceiptCheck.decided.is_(False))):
                if (other.counterparty or "").lower() in wanted and other.state in ("missing", "candidate", "ignored"):
                    other.state, other.note = "ignored", "Empfänger ausgeblendet"
                    hidden += 1
            shown = ", ".join(f"„{n}“" for n in names[:5]) + (f" und {len(names) - 5} weitere" if len(names) > 5 else "")
            msg = f"{len(names)} Empfänger ausgeblendet ({shown}) – {hidden} Buchung{'en' if hidden != 1 else ''}"
        else:
            msg = "Unbekannte Aktion"
        return RedirectResponse(f"/receipts?state={quote(state)}&msg={quote(msg)}", status_code=303)

    @app.post("/receipts/{row_id}/{action}")
    def receipts_action(row_id: int, action: str, doc_id: str = Form(""), state: str = Form("open"), mode: str = Form("doc"),
                        same_amount: str = Form(""),
                        session: Session = Depends(get_session)):
        row = session.get(ReceiptCheck, row_id)
        if row is None:
            raise HTTPException(404)
        if action == "link":
            ids = selection.parse_ids(doc_id)
            if not ids:
                msg = "Bitte eine Paperless-ID eingeben"
            else:
                problem = ensure_indexed(session, ids[0])
                if problem:
                    msg = problem
                else:
                    receipts.link(session, row, ids[0])
                    msg = "Beleg zugeordnet (nur im Companion)"
                    linked_doc = session.get(Document, ids[0])
                    if linked_doc.invoice is not None and linked_doc.invoice.status == "open":
                        msg += (" – die Rechnung ist noch offen: im Reiter „Zugeordnet“ kannst du die Buchung als Zahlung "
                                "oder Teilzahlung übernehmen")
        elif action == "ignore":
            receipts.ignore(row)
            msg = "Als „kein Beleg nötig“ markiert"
        elif action == "ignore-counterparty":
            receipts.set_ignored_counterparties(session, [*receipts.ignored_counterparties(session), row.counterparty])
            for other in session.scalars(select(ReceiptCheck).where(ReceiptCheck.decided.is_(False))):
                if other.counterparty.lower() == row.counterparty.lower():
                    other.state, other.note = "ignored", "Empfänger ausgeblendet"
            msg = f"„{row.counterparty}“ wird künftig ausgeblendet"
        elif action == "always" and row.document_id:
            receipts.set_fixed(session, row.counterparty, row.document_id, mode, row.amount if same_amount else None)
            entry = receipts.fixed_documents(session).get(receipts.party_key(row.counterparty))
            for other in session.scalars(select(ReceiptCheck).where(ReceiptCheck.decided.is_(False))):
                if receipts.party_key(other.counterparty) == receipts.party_key(row.counterparty):
                    target, note = receipts.fixed_target(session, entry, other.tx_date, other.amount)
                    if target:
                        other.state, other.document_id, other.candidates, other.note = "linked", target, None, note
            if same_amount:
                msg = (f"Buchungen an „{row.counterparty}“ über {row.amount:.2f} € werden künftig immer diesem Dokument "
                       "zugeordnet – andere Beträge bleiben einzeln").replace(".", ",", 1)
            elif isinstance(entry, dict):
                msg = f"Buchungen an „{row.counterparty}“ gehören künftig zum jeweils neuesten Dokument des Korrespondenten"
            else:
                msg = f"Buchungen an „{row.counterparty}“ werden künftig immer diesem Dokument zugeordnet"
        elif action == "always-off":
            receipts.set_fixed(session, row.counterparty, None, amount=row.amount)
            msg = f"Feste Zuordnung für „{row.counterparty}“ aufgehoben"
        elif action == "reopen":
            receipts.reopen(row)
            msg = "Wieder offen"
        else:
            raise HTTPException(400)
        return RedirectResponse(f"/receipts?state={quote(state)}&msg={quote(msg)}", status_code=303)

    @app.post("/receipts-unignore")
    def receipts_unignore(name: str = Form(...), session: Session = Depends(get_session)):
        receipts.set_ignored_counterparties(session, [n for n in receipts.ignored_counterparties(session) if n != name])
        for row in session.scalars(select(ReceiptCheck).where(ReceiptCheck.decided.is_(False), ReceiptCheck.state == "ignored")):
            receipts.reopen(row)
        return RedirectResponse(f"/receipts?msg={quote(f'„{name}“ wird wieder geprüft (beim nächsten Lauf)')}", status_code=303)
