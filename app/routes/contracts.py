"""Verträge und Abos, Kündigungen, regelmäßige Zahlungen und Buchungen.

Aus app/main.py ausgelagert; `register` hängt die Seiten an die App. Gemeinsame Helfer aus
`create_app` (z.B. render, today, settings) kommen über `ctx`."""

import json
from datetime import date, timedelta
from urllib.parse import quote

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cancellations, deadlines, events, notices, pipeline, receipts, recurring, reserves, seriesdocs
from app.db import get_session
from app.firefly import FireflyError, Transaction
from app.models import Contract, Document
from app.worker import make_firefly
from app.main import request_worker


def register(app, ctx):
    ensure_indexed = ctx.ensure_indexed
    firefly_cache = ctx.firefly_cache
    render = ctx.render
    settings = ctx.settings
    today = ctx.today

    @app.get("/contracts", response_class=HTMLResponse)
    def contracts(request: Request, msg: str = "", session: Session = Depends(get_session)):
        t = today()
        rows = []
        for c in session.scalars(select(Contract)):
            rows.append((c, deadlines.compute(deadlines.terms_from_contract(c), t)))
        rows.sort(key=lambda r: (r[0].status != "active", r[1].cancel_by or date.max))
        rec = recurring.findings(session, t)
        return render(request, "contracts.html", rows=rows, fixed_costs=events.monthly_fixed_costs(session), msg=msg,
                      recurring_counts={k: len(rec[k]) for k in ("unknown", "changed", "missing")},
                      reserve=reserves.collect(session, t),
                      recurring_sums=rec.get("sums"),
                      cancels=cancellations.pending(session),
                      all_contracts=sorted(session.scalars(select(Contract)), key=lambda c: (c.name or "").lower()))

    @app.post("/cancellations/{doc_id}")
    def cancellation_action(doc_id: int, action: str = Form("apply"), contract_id: str = Form(""), contract_doc: str = Form(""),
                            cancelled_on: str = Form(""), effective: str = Form(""),
                            session: Session = Depends(get_session)):
        """Kündigungsbestätigung übernehmen (Vertrag als gekündigt markieren) oder ausblenden."""
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        if action == "dismiss":
            cancellations.dismiss(doc)
            return RedirectResponse(f"/contracts?msg={quote('Ausgeblendet')}", status_code=303)
        contract = session.get(Contract, int(contract_id)) if contract_id.isdigit() else None
        if wanted := contract_doc.strip().lstrip("#"):  # Paperless-ID des Vertragsdokuments
            if wanted.isdigit() and (problem := ensure_indexed(session, int(wanted))):
                return RedirectResponse(f"/contracts?msg={quote(problem)}#kuendigungen", status_code=303)
            cdoc = session.get(Document, int(wanted)) if wanted.isdigit() else None
            if cdoc is None or cdoc.contract is None:
                msg = f"#{wanted} ist im Companion (noch) kein Vertrag – bitte erst öffnen, bei „Art“ Vertrag wählen und bestätigen"
                return RedirectResponse(f"/contracts?msg={quote(msg)}#kuendigungen", status_code=303)
            contract = cdoc.contract
        if contract is None:
            return RedirectResponse(f"/contracts?msg={quote('Bitte den Vertrag auswählen')}#kuendigungen", status_code=303)
        try:
            day, end = pipeline.coerce("date", cancelled_on or None), pipeline.coerce("date", effective or None)
        except ValueError:
            return RedirectResponse(f"/contracts?msg={quote('Datum ungültig')}#kuendigungen", status_code=303)
        cancellations.apply(session, doc, contract, day, end)
        msg = f"„{contract.name or contract.provider}“ ist als gekündigt markiert" + (f" (endet {end:%d.%m.%Y})" if end else "")
        return RedirectResponse(f"/contracts?msg={quote(msg)}", status_code=303)

    def new_abo(session: Session, name: str, payee: str | None, monthly: float | None, start: date | None,
                interval: int = 1) -> Contract:
        contract = Contract(document_id=None, name=name, provider=name, payee=payee, start_date=start,
                            renewal_mode="indefinite", notice_value=1, notice_unit="months", notice_to="any", status="active")
        contract.set_payment(monthly * interval if monthly is not None else None, interval)
        session.add(contract)
        session.flush()
        return contract

    @app.post("/contracts/new")
    def contract_new(name: str = Form(...), session: Session = Depends(get_session)):
        """Abo ohne Dokument von Hand anlegen (z.B. Streaming, App-Abo) – nur im Companion."""
        contract = new_abo(session, name.strip() or "Abo", name.strip() or None, None, today())
        return RedirectResponse(f"/contracts/{contract.id}?msg={quote('Abo angelegt – Angaben prüfen und speichern')}",
                                status_code=303)

    @app.get("/contracts/{contract_id}", response_class=HTMLResponse)
    def contract_detail(request: Request, contract_id: int, msg: str = "", session: Session = Depends(get_session)):
        """Abo ohne Dokument bearbeiten (Verträge mit Dokument werden auf der Dokumentseite bearbeitet)."""
        c = session.get(Contract, contract_id)
        if c is None:
            raise HTTPException(404)
        if c.document_id:
            return RedirectResponse(f"/documents/{c.document_id}", status_code=303)
        deadline = deadlines.compute(deadlines.terms_from_contract(c), today())
        series = [x for x in recurring.stored(session) if x.contract_id == c.id]
        notice_list = notices.notices_of(session, c.id)
        return render(request, "contract.html", c=c, msg=msg, deadline=deadline, series=series,
                      doc_suggestions=seriesdocs.contract_doc_suggestions(session, c), notice_list=notice_list,
                      next_dates=notices.next_dates(notice_list[0], today()) if notice_list else [])

    @app.post("/contracts/{contract_id}/notice")
    def contract_attach_notice(contract_id: int, doc_id: str = Form(""), session: Session = Depends(get_session)):
        """Dokument als Bescheid an eine Zahlungspflicht hängen – Verknüpfungen des Dokuments bleiben erhalten."""
        c = session.get(Contract, contract_id)
        wanted = doc_id.strip().lstrip("#")
        if c is None:
            raise HTTPException(404)
        if not wanted.isdigit():
            return RedirectResponse(f"/contracts/{c.id}?msg={quote('Bitte ein Dokument wählen')}#bescheide", status_code=303)
        if problem := ensure_indexed(session, int(wanted)):
            return RedirectResponse(f"/contracts/{c.id}?msg={quote(problem)}#bescheide", status_code=303)
        doc = session.get(Document, int(wanted))
        kept = notices.attach(session, c, doc)
        request_worker(app)
        msg = f"„{doc.title or doc.id}“ ist jetzt ein Bescheid zu „{c.label}“ – Angaben werden erkannt, dann in der Inbox prüfen"
        return RedirectResponse(f"/contracts/{c.id}?msg={quote(' · '.join([msg, *kept]))}#bescheide", status_code=303)

    @app.get("/contracts/{contract_id}/doc-search", response_class=HTMLResponse)
    def contract_doc_search(request: Request, contract_id: int, q: str = "", session: Session = Depends(get_session)):
        """Dokument für ein Abo suchen (Titel, Absender, Dateiname, Paperless-ID) – zum Anhängen als Vertragsdokument."""
        from types import SimpleNamespace

        c = session.get(Contract, contract_id)
        if c is None:
            raise HTTPException(404)
        docs = receipts.search_documents(session, SimpleNamespace(tx_date=today()), q.strip().lstrip("#"), limit=10)
        return render(request, "_contract_docs.html", docs=docs, c=c)

    @app.post("/contracts/{contract_id}")
    async def contract_save(request: Request, contract_id: int, session: Session = Depends(get_session)):
        c = session.get(Contract, contract_id)
        if c is None or c.document_id:
            raise HTTPException(404)
        form = dict(await request.form())
        action = form.get("action", "save")
        if action == "delete":
            session.delete(c)
            return RedirectResponse(f"/contracts?msg={quote(f'Abo „{c.label}“ gelöscht')}", status_code=303)
        if action == "attach":
            wanted = str(form.get("doc_id") or "").strip().lstrip("#")
            if not wanted.isdigit():
                return RedirectResponse(f"/contracts/{c.id}?msg={quote('Bitte die Paperless-ID des Dokuments eingeben')}",
                                        status_code=303)
            if problem := ensure_indexed(session, int(wanted)):
                return RedirectResponse(f"/contracts/{c.id}?msg={quote(problem)}", status_code=303)
            doc = session.get(Document, int(wanted))
            if doc.contract is not None:
                return RedirectResponse(f"/contracts/{c.id}?msg={quote('Zu diesem Dokument gibt es schon einen Vertrag')}",
                                        status_code=303)
            c.document_id = doc.id
            doc.kind, doc.kind_source, doc.review_state = "contract", "manual", "confirmed"
            return RedirectResponse(f"/documents/{doc.id}?msg={quote('Dokument angehängt – das Abo ist jetzt ein Vertrag mit Dokument')}",
                                    status_code=303)
        values = pipeline.parse_values("contract", form)
        for name in pipeline.FIELD_TYPES["contract"]:
            if name in ("name", "renewal_mode", "notice_unit", "notice_to", "status"):
                setattr(c, name, values.get(name) or getattr(c, name))
            elif name not in ("monthly_cost", "payment_amount", "payment_interval"):
                setattr(c, name, values.get(name))
        amount = values.get("payment_amount") if values.get("payment_amount") is not None else values.get("monthly_cost")
        c.set_payment(amount, values.get("payment_interval") or 1)
        c.payee = (form.get("payee") or "").strip() or None
        if "category" in form:
            notices.convert_contract(session, c, form.get("category") == "notice")
        return RedirectResponse(f"/contracts/{c.id}?msg={quote('Gespeichert')}", status_code=303)

    @app.post("/contracts/{contract_id}/cancelled")
    def contract_cancelled(contract_id: int, cancelled_on: str = Form(""), session: Session = Depends(get_session)):
        c = session.get(Contract, contract_id)
        if c is None:
            raise HTTPException(404)
        c.status = "cancelled"
        c.cancelled_on = pipeline.coerce("date", cancelled_on) or today()
        pipeline.touch_contract(c, ["status", "cancelled_on"])
        return RedirectResponse("/contracts", status_code=303)

    @app.get("/recurring", response_class=HTMLResponse)
    def recurring_page(request: Request, msg: str = "", session: Session = Depends(get_session)):
        """Regelmäßige Zahlungen: Abos ohne Vertrag, Betragsänderungen, ausgebliebene Abbuchungen."""
        data = recurring.findings(session, today())
        contracts = sorted(session.scalars(select(Contract)), key=lambda c: (c.name or c.provider or "").lower())
        return render(request, "recurring.html", msg=msg, data=data, contracts=contracts,
                      contract_by_id={c.id: c for c in contracts}, firefly_enabled=settings.firefly_enabled)

    @app.post("/recurring/bookings")
    async def recurring_bookings(request: Request, session: Session = Depends(get_session)):
        """Buchungsliste einer Serie: einzelne oder angehakte Buchungen herausnehmen, ausgenommene wieder aufnehmen."""
        form = await request.form()
        key, back = str(form.get("key") or ""), str(form.get("back") or "")
        target = back if back.startswith("/") and not back.startswith("//") else "/recurring"
        op = str(form.get("op") or "")
        if op in ("split-abo", "split-contract"):
            ids = [str(t) for t in form.getlist("tx")]
            if not ids:
                return RedirectResponse(f"{target}?msg={quote('Keine Buchung angehakt')}#s-{quote(key)}", status_code=303)
            contract = None
            if op == "split-contract":
                cid = str(form.get("contract_id") or "")
                contract = session.get(Contract, int(cid)) if cid.isdigit() else None
                if contract is None:
                    return RedirectResponse(f"{target}?msg={quote('Bitte einen Vertrag wählen')}#s-{quote(key)}", status_code=303)
            new_key = recurring.split(session, key, ids)
            new = next((x for x in recurring.stored(session) if x.key == new_key), None)
            if new is None:
                return RedirectResponse(f"{target}?msg={quote('Buchungen nicht gefunden')}", status_code=303)
            if contract is None:  # neues Abo aus den angehakten Buchungen
                from statistics import median

                monthly = round(median(new.amounts) / new.months, 2)
                contract = new_abo(session, new.payee, new.payee, monthly, date.fromisoformat(new.dates[0]), new.months)
                recurring.link_contract(session, new_key, contract.id)
                receipts.sync_payments(session)
                msg = f"{len(ids)} Buchungen als neues Abo übernommen – Name, Laufzeit und Kündigungsfrist prüfen"
                return RedirectResponse(f"/contracts/{contract.id}?msg={quote(msg)}", status_code=303)
            recurring.link_contract(session, new_key, contract.id)
            receipts.sync_payments(session)
            msg = f"{len(ids)} Buchungen gehören jetzt zu „{contract.label}“"
            return RedirectResponse(f"{target}?msg={quote(msg)}", status_code=303)
        if one := form.get("include_one"):
            msg = "Buchung wieder aufgenommen" if recurring.include(session, str(one)) else "Buchung nicht gefunden"
        else:
            ids = [str(form["exclude_one"])] if form.get("exclude_one") else [str(t) for t in form.getlist("tx")]
            if not ids:
                return RedirectResponse(f"{target}?msg={quote('Keine Buchung angehakt')}#s-{quote(key)}", status_code=303)
            count = recurring.exclude_many(session, key, ids)
            msg = (f"{count} Buchung{'en' if count != 1 else ''} herausgenommen – gehören nicht mehr dazu und sind auf der "
                   "Belegseite wieder frei")
        receipts.sync_payments(session)
        return RedirectResponse(f"{target}?msg={quote(msg)}#s-{quote(key)}", status_code=303)

    @app.post("/recurring/dismiss-many")
    async def recurring_dismiss_many(request: Request, session: Session = Depends(get_session)):
        """Mehrere „Ohne Vertrag“-Einträge auf einmal ausblenden (nur Buchungen, kein Vertrag dahinter)."""
        form = await request.form()
        tokens = [str(t) for t in form.getlist("token") if str(t).startswith("unknown:")]
        for token in tokens:
            recurring.dismiss(session, token)
        msg = f"{len(tokens)} Einträge ausgeblendet" if tokens else "Nichts angehakt"
        return RedirectResponse(f"/recurring?msg={quote(msg)}", status_code=303)

    @app.get("/recurring/doc-search", response_class=HTMLResponse)
    def recurring_doc_search(request: Request, key: str = "", q: str = "", session: Session = Depends(get_session)):
        """Vertragsdokument zu einer regelmäßigen Zahlung suchen (Titel, Absender, Dateiname, Paperless-ID)."""
        from types import SimpleNamespace

        series = next((x for x in recurring.stored(session) if x.key == key), None)
        if series is None:
            raise HTTPException(404)
        docs = receipts.search_documents(session, SimpleNamespace(tx_date=date.fromisoformat(series.dates[0])), q, limit=10)
        return render(request, "_recurring_docs.html", docs=docs, key=key, q=q)

    def contract_back(c: Contract) -> str:
        return f"/documents/{c.document_id}#abbuchungen" if c.document_id else f"/contracts/{c.id}"

    def booking_form(c: Contract | None) -> tuple[str, float | None, dict]:
        """Vorbelegung: gemerkte Suche, sonst Empfänger und Betrag des Vertrags."""
        if c is None:
            return "", None, {k: "" for k in recurring.MARKS}
        rule = c.booking_rule or {}
        if rule:
            return rule.get("q") or "", rule.get("amount"), {k: rule.get(k) or "" for k in recurring.MARKS}
        return c.payee or c.provider or c.name or "", c.payment_amount, {k: "" for k in recurring.MARKS}

    def cached_withdrawals(client, start: date) -> list:
        return firefly_cache.withdrawals(client, start, today())

    def cached_names(client) -> dict[str, list[str]]:
        return firefly_cache.names(client, recurring.MARKS)

    @app.get("/contracts/{contract_id}/bookings", response_class=HTMLResponse)
    def contract_bookings(request: Request, contract_id: int, q: str | None = None, amount: str = "", category: str = "",
                          tag: str = "", bill: str = "", budget: str = "", years: str = "", msg: str = "",
                          fresh: str = "", session: Session = Depends(get_session)):
        """Buchungen in Firefly suchen und einem Vertrag/Abo zuordnen – nach Text, Betrag und Firefly-Merkmalen
        (Kategorie, Tag, Firefly-Abo, Budget). Die Seite öffnet sofort mit vorbelegten Kriterien (gemerkte Suche bzw.
        Empfänger und Betrag des Vertrags); gesucht wird erst auf Knopfdruck."""
        c = session.get(Contract, contract_id)
        if c is None:
            raise HTTPException(404)
        return booking_page(request, session, c, q, amount, {"category": category, "tag": tag, "bill": bill, "budget": budget},
                            years, msg, fresh)

    @app.get("/bookings", response_class=HTMLResponse)
    def bookings_search(request: Request, q: str | None = None, amount: str = "", category: str = "", tag: str = "",
                        bill: str = "", budget: str = "", years: str = "", msg: str = "", fresh: str = "",
                        session: Session = Depends(get_session)):
        """Buchungen frei suchen – angehakte als neues Abo anlegen oder einem vorhandenen Vertrag zuordnen."""
        return booking_page(request, session, None, q, amount, {"category": category, "tag": tag, "bill": bill, "budget": budget},
                            years, msg, fresh)

    def booking_page(request: Request, session: Session, c: Contract | None, q: str | None, amount: str, marks: dict,
                     years: str, msg: str, fresh: str):
        max_years = max(1, round(settings.recurring_lookback_days / 365))
        span = int(years) if years.isdigit() and 0 < int(years) <= max_years else max_years
        if fresh:
            firefly_cache.clear()
        searched = q is not None
        if searched:
            try:
                value = (float(amount.replace(".", "").replace(",", ".")) if "," in amount else float(amount)
                         if amount.strip() else None)
            except ValueError:
                value = None
        else:
            q, value, marks = booking_form(c)
        hits, error, choices = [], "", {k: [] for k in recurring.MARKS}
        client = make_firefly(settings)
        if client is None:
            error = "Firefly III ist nicht eingerichtet"
        else:
            try:
                choices = cached_names(client)
                if searched and (q or value is not None or any(v.strip() for v in marks.values())):
                    history = cached_withdrawals(client, today() - timedelta(days=span * 365))
                    hits = recurring.search_bookings(history, q, value, marks)[:300]
            except FireflyError as exc:
                error = f"Firefly nicht erreichbar: {exc}"
            finally:
                client.close()
        owner: dict[str, tuple] = {}
        for x in recurring.stored(session):
            for t in x.tx_ids:
                owner[t] = (x.key, x.contract_id, x.payee)
        labels = {k.id: k.label for k in session.scalars(select(Contract))}
        ex = recurring.excluded(session)
        rows = []
        for t in hits:
            key, cid, payee = owner.get(t.journal_id, (None, None, None))
            mine = c is not None and cid == c.id
            rows.append({"tx": t, "mine": mine, "other": labels.get(cid) if cid and not mine else
                         (f"erkannt bei „{payee}“" if key and not cid else ""), "excluded": t.journal_id in ex,
                         "data": json.dumps({"id": t.journal_id, "g": t.group_id, "d": t.date.isoformat(), "a": t.amount,
                                             "c": t.counterparty, "t": t.description})})
        shown = f"{value:.2f}".replace(".", ",") if value is not None else ""
        preset = booking_form(c)
        prefilled = ((preset[0] or "").strip().lower() == (q or "").strip().lower() and preset[1] == value
                     and all((preset[2][k] or "").strip().lower() == (marks[k] or "").strip().lower() for k in marks))
        return render(request, "contract_bookings.html", c=c, q=q, amount=shown, marks=marks, rows=rows, searched=searched,
                      prefilled=prefilled, loaded=firefly_cache.loaded,
                      error=error, msg=msg, back=contract_back(c) if c else "/recurring", mark_names=recurring.MARKS,
                      choices=choices, all_contract_list=sorted(session.scalars(select(Contract)), key=lambda k: k.label.lower()),
                      years=span, year_options=[y for y in (1, 2, 3, 5, 10) if y < max_years] + [max_years],
                      rule={"q": q, "amount": value, **marks}, firefly_enabled=settings.firefly_enabled)

    def picked_transactions(form) -> list:
        txs = []
        for raw in form.getlist("tx"):
            try:
                d = json.loads(str(raw))
                txs.append(Transaction(journal_id=str(d["id"]), group_id=str(d.get("g") or ""), date=date.fromisoformat(d["d"]),
                                       amount=float(d["a"]), counterparty=str(d.get("c") or ""), iban=None,
                                       description=str(d.get("t") or ""), text=str(d.get("t") or "")))
            except (ValueError, KeyError, TypeError):
                continue
        return txs

    def rule_from_form(form) -> dict | None:
        try:
            rule = json.loads(str(form.get("rule") or "{}"))
        except ValueError:
            rule = {}
        rule = {k: v for k, v in rule.items() if k in ("q", "amount", *recurring.MARKS) and v not in ("", None)}
        return rule or None

    @app.post("/bookings")
    async def bookings_create(request: Request, session: Session = Depends(get_session)):
        """Angehakte Buchungen als neues Abo anlegen oder einem vorhandenen Vertrag zuordnen."""
        from statistics import median

        form = await request.form()
        txs = picked_transactions(form)
        if not txs:
            return RedirectResponse(f"/bookings?msg={quote('Keine Buchung angehakt')}", status_code=303)
        if form.get("op") == "contract":
            cid = str(form.get("contract_id") or "")
            c = session.get(Contract, int(cid)) if cid.isdigit() else None
            if c is None:
                return RedirectResponse(f"/bookings?msg={quote('Bitte einen Vertrag wählen')}", status_code=303)
            msg = f"{len(txs)} Buchung{'en gehören' if len(txs) != 1 else ' gehört'} jetzt zu „{c.label}“"
        else:
            payees = [recurring.payee_of(t.counterparty, t.description) for t in txs]
            payee = max(set(payees), key=payees.count)
            name = str(form.get("name") or "").strip() or payee
            months = recurring._rhythm(sorted(t.date for t in txs)) or 1
            c = new_abo(session, name, payee, round(median(t.amount for t in txs) / months, 2), min(t.date for t in txs), months)
            msg = f"Abo „{name}“ mit {len(txs)} Buchung{'en' if len(txs) != 1 else ''} angelegt – Laufzeit und Kündigungsfrist prüfen"
        if form.get("remember") == "1":
            c.booking_rule = rule_from_form(form)
        recurring.assign(session, c.id, txs)
        receipts.sync_payments(session)
        base, _, frag = contract_back(c).partition("#")
        return RedirectResponse(f"{base}?msg={quote(msg)}{'#' + frag if frag else ''}", status_code=303)

    @app.post("/contracts/{contract_id}/bookings")
    async def contract_bookings_assign(request: Request, contract_id: int, session: Session = Depends(get_session)):
        c = session.get(Contract, contract_id)
        if c is None:
            raise HTTPException(404)
        form = await request.form()
        if form.get("op") == "forget":
            c.booking_rule = None
            return RedirectResponse(f"/contracts/{c.id}/bookings?msg={quote('Gemerkte Suche entfernt')}", status_code=303)
        txs = picked_transactions(form)
        remember = form.get("remember") == "1"
        if remember:
            c.booking_rule = rule_from_form(form)
        if not txs and not remember:
            msg = "Keine Buchung angehakt"
            return RedirectResponse(f"/contracts/{c.id}/bookings?msg={quote(msg)}", status_code=303)
        if txs:
            recurring.assign(session, c.id, txs)
            receipts.sync_payments(session)
        parts = [f"{len(txs)} Buchung{'en gehören' if len(txs) != 1 else ' gehört'} jetzt zu „{c.label}“"] if txs else []
        if remember:
            parts.append("Suche gemerkt – neue passende Buchungen werden beim nächsten Firefly-Abgleich automatisch zugeordnet"
                         if c.booking_rule else "Leere Suche nicht gemerkt")
        msg = " · ".join(parts)
        base, _, frag = contract_back(c).partition("#")
        return RedirectResponse(f"{base}?msg={quote(msg)}{'#' + frag if frag else ''}", status_code=303)

    @app.get("/recurring/invoices", response_class=HTMLResponse)
    def recurring_invoices(request: Request, key: str = "", back: str = "", msg: str = "",
                           session: Session = Depends(get_session)):
        """Rechnungen zu den Buchungen einer regelmäßigen Zahlung vorschlagen."""
        series = next((x for x in recurring.stored(session) if x.key == key), None)
        if series is None:
            raise HTTPException(404)
        rows = seriesdocs.pairs(session, series)
        target = back if back.startswith("/") and not back.startswith("//") else "/recurring"
        return render(request, "series_invoices.html", s=series, rows=rows, back=target, msg=msg)

    @app.get("/recurring/invoice-search", response_class=HTMLResponse)
    def recurring_invoice_search(request: Request, key: str = "", tx: str = "", q: str = "", back: str = "",
                                 session: Session = Depends(get_session)):
        """Rechnung für eine einzelne Abbuchung einer Serie von Hand suchen."""
        from types import SimpleNamespace

        series = next((x for x in recurring.stored(session) if x.key == key), None)
        if series is None or tx not in series.tx_ids:
            raise HTTPException(404)
        day = date.fromisoformat(series.dates[series.tx_ids.index(tx)])
        docs = receipts.search_documents(session, SimpleNamespace(tx_date=day), q.strip().lstrip("#"), limit=8)
        return render(request, "_series_doc_hits.html", docs=docs, key=key, tx=tx, back=back)

    @app.get("/recurring/invoice-pick", response_class=HTMLResponse)
    def recurring_invoice_pick(request: Request, key: str = "", q: str = "", session: Session = Depends(get_session)):
        """Mehrere Rechnungen suchen und automatisch auf die freien Buchungen der Serie verteilen (zum Anhaken)."""
        from types import SimpleNamespace

        series = next((x for x in recurring.stored(session) if x.key == key), None)
        if series is None:
            raise HTTPException(404)
        docs = receipts.search_documents(session, SimpleNamespace(tx_date=series.last_date), q.strip().lstrip("#"), limit=40)
        return render(request, "_series_pick.html", items=seriesdocs.assign_docs(session, series, docs), q=q)

    @app.post("/recurring/invoices")
    async def recurring_invoices_apply(request: Request, session: Session = Depends(get_session)):
        form = await request.form()
        key, back = str(form.get("key") or ""), str(form.get("back") or "")
        series = next((x for x in recurring.stored(session) if x.key == key), None)
        if series is None:
            raise HTTPException(404)
        picks = []
        for raw in form.getlist("pick"):
            tx_id, _, doc_id = str(raw).rpartition(":")
            if tx_id and doc_id.isdigit():
                picks.append((tx_id, int(doc_id)))
        count = seriesdocs.apply(session, series, picks)
        msg = f"{count} Rechnung{'en' if count != 1 else ''} zugeordnet" if count else "Nichts angehakt"
        return RedirectResponse(f"/recurring/invoices?key={quote(key)}&back={quote(back)}&msg={quote(msg)}", status_code=303)

    @app.post("/recurring/run")
    def recurring_run(session: Session = Depends(get_session)):
        client = make_firefly(settings)
        if client is None:
            return RedirectResponse(f"/recurring?msg={quote('Firefly III ist nicht eingerichtet')}", status_code=303)
        try:
            start = today() - timedelta(days=settings.recurring_lookback_days)
            history = list(client.withdrawals(start, today()))
            firefly_cache.store(start, history)  # die Buchungssuche nutzt dieselben Daten
            count = recurring.run(session, history)
            msg = f"{count} regelmäßige Zahlungen erkannt"
        except FireflyError as exc:
            msg = f"Firefly nicht erreichbar: {exc}"
        finally:
            client.close()
        return RedirectResponse(f"/recurring?msg={quote(msg)}", status_code=303)

    @app.post("/recurring/action")
    def recurring_action(action: str = Form(...), key: str = Form(""), token: str = Form(""), contract_id: str = Form(""),
                         doc_id: str = Form(""), monthly: str = Form(""), tx: str = Form(""), back: str = Form(""),
                         amount: str = Form(""), interval: str = Form(""),
                         session: Session = Depends(get_session)):
        series = next((s for s in recurring.stored(session) if s.key == key), None)
        target = back if back.startswith("/") and not back.startswith("//") else "/recurring"
        if action == "exclude":
            info = recurring.exclude(session, key, tx)
            receipts.sync_payments(session)  # auf der Belegseite sofort wieder frei
            amount = f"{info['amount']:.2f}".replace(".", ",") if info else ""
            msg = (f"Buchung vom {info['date'][8:10]}.{info['date'][5:7]}.{info['date'][:4]} ({amount} €) gehört nicht "
                   "mehr dazu – auf der Belegseite wieder frei") if info else "Buchung nicht gefunden"
            return RedirectResponse(f"{target}?msg={quote(msg)}#s-{quote(key)}", status_code=303)
        if action == "include":
            info = recurring.include(session, tx)
            receipts.sync_payments(session)
            msg = "Buchung wieder aufgenommen" if info else "Buchung nicht gefunden"
            return RedirectResponse(f"{target}?msg={quote(msg)}", status_code=303)
        if action == "dismiss":
            recurring.dismiss(session, token)
            msg = "Ausgeblendet"
        elif action == "abo" and series is not None:
            contract = new_abo(session, series.payee, series.payee, series.monthly, date.fromisoformat(series.dates[0]),
                               series.months)
            recurring.link_contract(session, series.key, contract.id)
            return RedirectResponse(f"/contracts/{contract.id}?msg={quote('Abo angelegt – Kündigungsfrist und Laufzeit prüfen')}",
                                    status_code=303)
        elif action == "link" and series is not None:
            contract = session.get(Contract, int(contract_id)) if contract_id.isdigit() else None
            if doc_id.strip().lstrip("#").isdigit():  # Paperless-ID des Vertragsdokuments
                wanted = int(doc_id.strip().lstrip("#"))
                if problem := ensure_indexed(session, wanted):
                    return RedirectResponse(f"/recurring?msg={quote(problem)}", status_code=303)
                doc = session.get(Document, wanted)
                contract = doc.contract
                if contract is None:  # Dokument wird hiermit zum Vertrag – Angaben aus den Abbuchungen
                    contract = Contract(document_id=doc.id, name=doc.title or series.payee,
                                        provider=doc.correspondent or series.payee, payee=series.payee,
                                        start_date=date.fromisoformat(series.dates[0]),
                                        renewal_mode="indefinite", notice_value=1, notice_unit="months", notice_to="any")
                    contract.set_payment(series.last_amount, series.months)
                    session.add(contract)
                    doc.kind, doc.kind_source, doc.review_state = "contract", "manual", "confirmed"
                    session.flush()
            if contract is None:
                return RedirectResponse(f"/recurring?msg={quote('Bitte einen Vertrag wählen oder seine Paperless-ID eingeben')}",
                                        status_code=303)
            recurring.link_contract(session, series.key, contract.id)
            if contract.monthly_cost is None:
                contract.set_payment(series.last_amount, series.months)
                pipeline.touch_contract(contract, "monthly_cost", "firefly")
            msg = f"„{series.payee}“ gehört zu „{contract.name or contract.provider}“"
        elif action == "cost" and contract_id.isdigit():
            contract = session.get(Contract, int(contract_id))
            value = pipeline.coerce("float", monthly or None)
            if contract is not None and value:
                old = contract.monthly_cost
                pay = pipeline.coerce("float", amount or None)
                if pay:  # Betrag und Rhythmus der Abbuchungen übernehmen (z.B. 89 € vierteljährlich)
                    contract.set_payment(pay, int(interval) if interval.isdigit() else 1)
                else:
                    contract.set_payment(value, 1)
                pipeline.touch_contract(contract, "monthly_cost", "firefly")
                msg = (f"Monatsbeitrag „{contract.name or contract.provider}“: {value:.2f} € (vorher "
                       f"{old:.2f} €)" if old else f"Monatsbeitrag „{contract.name or contract.provider}“: {value:.2f} €").replace(".", ",")
            else:
                msg = "Betrag ungültig"
        else:
            raise HTTPException(400)
        return RedirectResponse(f"/recurring?msg={quote(msg)}", status_code=303)
