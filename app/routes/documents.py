"""Dokumente: Liste, Detailseite, Inbox, Suche, Einzeln-Durchgehen, Sammelaufgaben und Verlauf.

Aus app/main.py ausgelagert; `register` hängt die Seiten an die App. Gemeinsame Helfer aus
`create_app` (z.B. render, today, settings) kommen über `ctx`."""

import time
from datetime import date, timezone
from urllib.parse import parse_qs, quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import activity, bulk, cancellations, cases, deadlines, fields, highlight, learning, metadata, notices, payments, pipeline, receipts, reimbursements, selection
from app.db import get_session
from app.firefly import FireflyError
from app.models import Case, Contract, Document, Invoice, ReceiptCheck
from app.paperless import PaperlessError
from app.worker import make_firefly, make_paperless
from app.main import MAX_FORM_FIELDS, QUICK_FIELDS, field_badges, form_values, quick_check, request_worker


def register(app, ctx):
    add_to_case = ctx.add_to_case
    ensure_indexed = ctx.ensure_indexed
    field_cache = ctx.field_cache
    meta_action = ctx.meta_action
    meta_query = ctx.meta_query
    render = ctx.render
    settings = ctx.settings
    today = ctx.today

    INBOX_COOKIE = "inbox_filter"
    INBOX_KEYS = ("kind", "q", "corr", "sort")

    def inbox_filter(request: Request) -> dict:
        """Filter der Inbox: aus der Adresse, sonst der zuletzt gewählte (Cookie) – damit „Bestätigen & nächstes“
        und „zurück zur Inbox“ im gefilterten Stapel bleiben."""
        params = request.query_params
        if not any(k in params for k in INBOX_KEYS) and "reset" not in params:
            params = parse_qs(request.cookies.get(INBOX_COOKIE, ""))
            params = {k: v[0] for k, v in params.items()}
        flt = {k: (params.get(k) or "").strip() for k in INBOX_KEYS}
        if flt["kind"] not in pipeline.KINDS:
            flt["kind"] = ""
        return flt

    def inbox_docs(session: Session, flt: dict, kind: bool = True) -> list[Document]:
        order = Document.created.asc().nulls_last() if flt.get("sort") == "old" else Document.created.desc().nulls_last()
        query = select(Document).where(Document.review_state == "pending").order_by(order, Document.id.desc())
        if kind and flt.get("kind"):
            query = query.where(Document.kind == flt["kind"])
        if flt.get("corr"):
            query = query.where(Document.correspondent == flt["corr"]) if flt["corr"] != "-" else \
                query.where(Document.correspondent.is_(None))
        for word in (flt.get("q") or "").split():
            pattern = f"%{word.lstrip('#')}%"
            conds = [Document.title.ilike(pattern), Document.correspondent.ilike(pattern),
                     Document.original_file_name.ilike(pattern), Document.document_type.ilike(pattern)]
            if word.lstrip("#").isdigit():
                conds.append(Document.id == int(word.lstrip("#")))
            query = query.where(or_(*conds))
        return list(session.scalars(query))

    def next_in_inbox(request: Request, session: Session, doc_id: int) -> Document | None:
        """Nächstes Dokument im (gefilterten) Inbox-Stapel; ist der Filter abgearbeitet, das nächste überhaupt."""
        docs = [d for d in inbox_docs(session, inbox_filter(request)) if d.id != doc_id]
        if docs:
            return docs[0]
        return next((d for d in inbox_docs(session, {}) if d.id != doc_id), None)

    @app.get("/inbox", response_class=HTMLResponse)
    def inbox(request: Request, msg: str = "", session: Session = Depends(get_session)):
        flt = inbox_filter(request)
        all_pending = inbox_docs(session, {k: v for k, v in flt.items() if k != "corr" and k != "q"}, kind=False)
        without_kind = inbox_docs(session, flt, kind=False)
        docs = [d for d in without_kind if not flt["kind"] or d.kind == flt["kind"]]
        kind_counts = {}
        for d in without_kind:
            kind_counts[d.kind] = kind_counts.get(d.kind, 0) + 1
        correspondents = sorted({d.correspondent for d in all_pending if d.correspondent}, key=metadata.locale_key)
        active = {k: v for k, v in flt.items() if v}
        quick = {d.id: quick_check(d) for d in docs if d.kind in pipeline.FIELD_TYPES}
        response = render(request, "inbox.html", docs=docs, msg=msg, flt=flt, kind_counts=kind_counts, quick=quick,
                          QUICK_FIELDS=QUICK_FIELDS,
                          total=len(all_pending), filtered=len(without_kind), correspondents=correspondents,
                          has_unnamed=any(not d.correspondent for d in all_pending),
                          qs=lambda **kw: urlencode({k: v for k, v in {**active, **kw}.items() if v}))
        response.set_cookie(INBOX_COOKIE, urlencode(active), max_age=30 * 86400, samesite="lax")
        return response

    def confirm_document(session: Session, doc: Document, values: dict) -> None:
        """Wie „Bestätigen“ auf der Prüfseite, nur mit den angezeigten Werten (Sammelbestätigung)."""
        learning.record_accuracy(session, doc, doc.kind, values)
        pipeline.apply_values(session, doc, doc.kind, values)
        pipeline.record_confirmation(doc, doc.kind, values, {}, {})
        if doc.kind == "reimbursement":
            reimbursements.record_confirmed(doc)
        doc.review_state = "confirmed"
        doc.auto_confirmed = False
        payments.record_confirmed_payment(session, doc)
        doc.writeback_pending = True

    @app.get("/history", response_class=HTMLResponse)
    def history(request: Request, session: Session = Depends(get_session)):
        """Verlauf: was du zuletzt getan hast und wo das Dokument jetzt steht."""
        entries = activity.recent(session, limit=300)
        docs = {d.id: d for d in session.scalars(select(Document).where(
            Document.id.in_({e.document_id for e in entries if e.document_id} or {-1})))}
        tz = ZoneInfo(settings.timezone)
        local = lambda dt: dt.replace(tzinfo=timezone.utc).astimezone(tz)  # noqa: E731
        return render(request, "history.html", entries=entries, docs=docs, local=local, state_of=activity.state_of,
                      page_name=activity.page_name)

    @app.get("/bulk", response_class=HTMLResponse)
    def bulk_page(request: Request, msg: str = "", session: Session = Depends(get_session)):
        """Sammelaufgaben: sichere Zuordnungen aus allen Bereichen, gesammelt übernehmen."""
        receipts.sync_payments(session)
        session.flush()
        sections = {
            "pay": bulk.payment_items(session),
            "rc": bulk.receipt_items(session),
            "doc": bulk.inbox_items(session, quick_check),
            "cancel": bulk.cancel_items(session),
            "rf": bulk.refund_items(session),
        }
        return render(request, "bulk.html", msg=msg, sections=sections, QUICK_FIELDS=QUICK_FIELDS,
                      firefly_enabled=settings.firefly_enabled)

    @app.post("/bulk/refresh")
    def bulk_refresh(session: Session = Depends(get_session)):
        """Firefly einmal abgleichen: Zahlungen zu Rechnungen und Belege zu Buchungen neu suchen."""
        client = make_firefly(settings)
        if client is None:
            return RedirectResponse(f"/bulk?msg={quote('Firefly III ist nicht eingerichtet')}", status_code=303)
        paperless = make_paperless(settings, timeout=30)
        try:
            pay = payments.run(session, client, settings, today())
            found = receipts.run(session, client, settings, today(), paperless)
            msg = (f"Firefly abgeglichen: {pay['suggested'] + pay['accepted']} Zahlungen zu Rechnungen, "
                   f"{found['candidate']} Buchungen mit möglichem Beleg")
        except (FireflyError, PaperlessError) as exc:
            msg = f"Abgleich nicht möglich: {exc}"
        finally:
            client.close()
            paperless.close()
        return RedirectResponse(f"/bulk?msg={quote(msg)}", status_code=303)

    @app.post("/bulk")
    async def bulk_apply(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        done = {"pay": 0, "rc": 0, "doc": 0, "cancel": 0, "rf": 0}
        skipped = 0
        for key in form.getlist("pick"):
            parts = str(key).split(":")
            try:
                if parts[0] == "pay" and payments.accept(session, int(parts[1])):
                    done["pay"] += 1
                elif parts[0] == "rc":
                    row = session.get(ReceiptCheck, int(parts[1]))
                    if row is not None and not row.decided and receipts.link(session, row, int(parts[2])):
                        done["rc"] += 1
                elif parts[0] == "doc":
                    doc = session.get(Document, int(parts[1]))
                    if doc is None or doc.review_state != "pending":
                        continue
                    values, missing = quick_check(doc)
                    if missing:
                        skipped += 1
                        continue
                    confirm_document(session, doc, values)
                    done["doc"] += 1
                elif parts[0] == "rf":
                    doc = session.get(Document, int(parts[1]))
                    if doc is not None and doc.invoice is not None and doc.invoice.refund_suggestion:
                        payments.accept_refund_suggestion(doc)
                        done["rf"] += 1
                elif parts[0] == "rfi":  # Rechnung ohne Dokument
                    inv = session.get(Invoice, int(parts[1]))
                    if inv is not None and inv.refund_suggestion:
                        payments.accept_refund_suggestion(inv)
                        done["rf"] += 1
                elif parts[0] == "cancel":
                    doc, contract = session.get(Document, int(parts[1])), session.get(Contract, int(parts[2]))
                    item = next((c for c in cancellations.pending(session) if doc and c["doc"].id == doc.id), None)
                    if doc is not None and contract is not None and item is not None:
                        cancellations.apply(session, doc, contract, item["date"], item["effective"])
                        done["cancel"] += 1
            except (ValueError, IndexError):
                continue
            session.flush()
        if done["doc"]:
            request_worker(app)
        labels = [(done["pay"], "Zahlungen übernommen"), (done["rc"], "Belege zugeordnet"),
                  (done["doc"], "Dokumente bestätigt"), (done["cancel"], "Verträge als gekündigt markiert"),
                  (done["rf"], "Rückerstattungen übernommen")]
        msg = ", ".join(f"{n} {label}" for n, label in labels if n) or "Nichts ausgewählt"
        if skipped:
            msg += f" · {skipped} übersprungen (Angaben fehlen)"
        return RedirectResponse(f"/bulk?msg={quote(msg)}", status_code=303)

    @app.post("/inbox/confirm")
    async def inbox_confirm(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        done, skipped = 0, 0
        for raw in form.getlist("ids"):
            doc = session.get(Document, int(raw)) if str(raw).isdigit() else None
            if doc is None or doc.review_state != "pending" or doc.kind not in pipeline.FIELD_TYPES:
                continue
            values, missing = quick_check(doc)
            if missing:
                skipped += 1
                continue
            confirm_document(session, doc, values)
            done += 1
        if done:
            request_worker(app)
        msg = f"{done} Dokument{'e' if done != 1 else ''} bestätigt"
        if skipped:
            msg += f", {skipped} übersprungen (Angaben fehlen – bitte einzeln prüfen)"
        return RedirectResponse(f"/inbox?msg={quote(msg)}", status_code=303)

    @app.get("/search")
    def search(q: str = "", session: Session = Depends(get_session)):
        """Suche oben in der Leiste: Paperless-ID öffnet das Dokument direkt (fehlt es im Companion, wird es aus
        Paperless geholt), sonst Trefferliste über das ganze Archiv."""
        needle = q.strip().lstrip("#")
        if needle.isdigit():
            problem = ensure_indexed(session, int(needle))
            if problem is None:
                return RedirectResponse(f"/documents/{int(needle)}", status_code=303)
            return RedirectResponse(f"/documents?view=all&q={quote(needle)}&msg={quote(problem)}", status_code=303)
        return RedirectResponse(f"/documents?view=all&q={quote(q.strip())}", status_code=303)

    @app.get("/documents", response_class=HTMLResponse)
    def documents(request: Request, msg: str = "", session: Session = Depends(get_session)):
        flt = selection.Filter.from_mapping(request.query_params)
        docs = flt.apply(session)
        return render(
            request, "documents.html", docs=docs[:500], total=len(docs), flt=flt, msg=msg,
            facets=selection.facets(session), settings_meta_mode=settings.meta_mode, METHODS=pipeline.METHODS, method_of=pipeline.analysis_method,
        )

    @app.post("/documents/analyze")
    async def documents_analyze(request: Request, session: Session = Depends(get_session)):
        """Ausgewählte oder alle gefilterten Dokumente zur Analyse einreihen."""
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        flt = selection.Filter.from_mapping(form)
        if form.get("scope") == "selected":
            ids = [int(i) for i in form.getlist("doc") if str(i).isdigit()]
            docs = [d for d in (session.get(Document, i) for i in ids) if d is not None]
        else:
            docs = flt.apply(session)
        skip_confirmed = form.get("include_confirmed") != "1"
        count = 0
        for doc in docs:
            if skip_confirmed and doc.review_state == "confirmed":
                continue
            if doc.extraction_state not in ("queued", "running"):
                doc.extraction_state = "queued"
                count += 1
        request_worker(app)
        msg = f"{count} Dokumente zur Analyse eingereiht"
        if skip_confirmed and any(d.review_state == "confirmed" for d in docs):
            msg += " (bereits bestätigte übersprungen)"
        query = flt.query_string()
        return RedirectResponse(f"/documents?{query}{'&' if query else ''}msg={quote(msg)}", status_code=303)

    @app.post("/documents/suggest-meta")
    async def documents_suggest_meta(request: Request, session: Session = Depends(get_session)):
        """Für ausgewählte oder alle gefilterten Dokumente Metadaten-Vorschläge anfordern."""
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        flt = selection.Filter.from_mapping(form)
        if form.get("scope") == "selected":
            ids = [int(i) for i in form.getlist("doc") if str(i).isdigit()]
            docs = [d for d in (session.get(Document, i) for i in ids) if d is not None]
        else:
            docs = flt.apply(session)
        count = 0
        for doc in docs:
            if doc.meta_state not in ("queued", "running"):
                doc.meta_state = "queued"
                count += 1
        request_worker(app)
        msg = f"{count} Dokumente für Metadaten-Vorschläge eingereiht"
        query = flt.query_string()
        return RedirectResponse(f"/documents?{query}{'&' if query else ''}msg={quote(msg)}", status_code=303)

    @app.post("/documents/{doc_id}/meta")
    async def document_meta(doc_id: int, request: Request, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        action, keys = form.get("action"), [str(k) for k in form.getlist("item")]
        if action == "suggest":
            doc.meta_state = "queued"
            request_worker(app)
            msg = "Metadaten-Vorschlag angefordert"
        elif action in ("accept", "dismiss", "withdraw", "transfer"):
            msg = meta_action(session, action, {doc_id: keys}, {doc_id: str(form.get("title") or "")})
        else:
            raise HTTPException(400)
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}#metadata", status_code=303)

    def back_link(request: Request, doc_id: int) -> str | None:
        """Seite, von der aus das Dokument geöffnet wurde (z.B. Rechnungen) – dorthin geht es nach dem Speichern zurück."""
        from urllib.parse import parse_qsl, urlencode, urlsplit

        ref = urlsplit(request.headers.get("referer") or "")
        if ref.netloc and ref.netloc != request.url.netloc:
            return None
        if not ref.path or ref.path.startswith(f"/documents/{doc_id}") or not ref.path.startswith("/"):
            return None
        query = urlencode([(k, v) for k, v in parse_qsl(ref.query) if k != "msg"])  # alte Meldung nicht wiederholen
        return ref.path + (f"?{query}" if query else "")

    def field_definitions(paperless) -> dict | None:
        """Custom-Field-Definitionen (5 Minuten zwischengespeichert); None, wenn Paperless sie nicht liefert."""
        key = tuple(sorted(fields.role_names(settings).items()))  # Feldnamen geändert -> neu zuordnen
        if time.monotonic() - field_cache["at"] > 300 or field_cache["defs"] is None or field_cache["key"] != key:
            try:
                raw = paperless.custom_field_definitions()
                field_cache["defs"] = fields.resolve(raw, settings)
                field_cache["names"] = sorted((d.get("name") or "" for d in raw), key=str.lower)
                field_cache["at"], field_cache["key"] = time.monotonic(), key
            except PaperlessError as exc:
                field_cache["error"] = "forbidden" if "403" in str(exc) else "error"
                return None
        field_cache["error"] = None
        return field_cache["defs"]

    @app.get("/documents/{doc_id}", response_class=HTMLResponse)
    def document_detail(request: Request, doc_id: int, msg: str = "", session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404, "Dokument nicht gefunden")
        values, from_record = form_values(doc)
        src = field_badges(doc, from_record)
        deadline = None
        if doc.contract:
            deadline = deadlines.compute(deadlines.terms_from_contract(doc.contract), today())
        open_cases = session.scalars(select(Case).where(Case.status == "open").order_by(Case.title)).all()
        text_html, text_found, text_error = None, set(), None
        paperless_names: list[str] = []
        related_field = None  # gefunden | fehlt | None (unbekannt)
        paperless = make_paperless(settings, timeout=15)
        try:
            data = paperless.get_document(doc_id)
            content = data.get("content") or ""
            text_html, text_found = highlight.highlight(content, doc.suggestions or {})
            paperless_names = list(paperless.names("correspondents").values())
            # Feldwerte frisch aus Paperless (z.B. gerade gesetztes „gehört zu“), ohne auf den nächsten Abgleich zu warten
            defs = field_definitions(paperless)
            if defs is None and field_cache.get("error") == "forbidden":
                related_field = "forbidden"
            if defs is not None:
                related_field = "found" if "related" in defs else "missing"
                if "custom_fields" in data:  # nur auffrischen, wenn Paperless die Feldwerte mitliefert
                    live = fields.extract(data["custom_fields"], defs)
                    if live != (doc.paperless_fields or {}):
                        doc.paperless_fields = live
        except PaperlessError as exc:
            text_error = text_error or str(exc)
        finally:
            paperless.close()
        return render(
            request, "document.html", doc=doc, values=values, from_record=from_record, src=src,
            SOURCE_LABELS=pipeline.SOURCE_LABELS,
            sugg=doc.suggestions or {}, deadline=deadline,
            doc_cases=cases.cases_for_document(session, doc_id), open_cases=open_cases,
            related=[(i, session.get(Document, i)) for i in sorted(pipeline.related_ids(session, doc_id))],
            pf=doc.paperless_fields or {}, settings=settings, msg=msg,
            text_html=text_html, text_found=text_found, text_error=text_error, HL_LABELS=highlight.LABELS,
            meta_items=metadata.pending(doc, everything=True), META_SOURCES=metadata.SOURCES,
            correspondents=metadata.correspondent_names(session, paperless_names),
            refund=reimbursements.summary(session, doc) if doc.kind == "reimbursement" else None,
            related_field=related_field, back=back_link(request, doc_id), paperless_field_names=field_cache.get("names"),
            doc_correspondent=metadata.effective(doc.tags, doc.correspondent, doc.document_type, doc.meta_accepted)[1],
            pending_left=session.scalar(
                select(func.count()).select_from(Document).where(Document.review_state == "pending", Document.id != doc_id)
            ),
            inbox_left=len([d for d in inbox_docs(session, inbox_filter(request)) if d.id != doc_id])
            if doc.review_state == "pending" else 0,
        )

    @app.get("/documents/{doc_id}/preview")
    def document_preview(doc_id: int, kind: str = "preview"):
        """Vorschau aus Paperless durchreichen – der Paperless-Token bleibt auf dem Server."""
        if kind not in ("preview", "thumb"):
            raise HTTPException(404)
        paperless = make_paperless(settings, timeout=60)
        try:
            content, content_type = paperless.preview(doc_id, kind)
        except PaperlessError as exc:
            raise HTTPException(502, f"Vorschau nicht verfügbar: {exc}") from exc
        finally:
            paperless.close()
        return Response(content, media_type=content_type, headers={
            "Content-Disposition": "inline", "Cache-Control": "private, max-age=600",
        })

    @app.get("/documents/{doc_id}/firefly-search", response_class=HTMLResponse)
    def document_firefly_search(request: Request, doc_id: int, amount: str = "", start: str = "", end: str = "", q: str = "",
                                refund: str = "", session: Session = Depends(get_session)):
        """Buchungen in Firefly zu diesem Dokument suchen (Ergebnisliste wird in die Seite geladen).
        Mit refund=1: Geldeingänge als Rückerstattung einer Rechnung."""
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        is_refund = bool(refund) and doc.invoice is not None
        d = payments.refund_defaults(doc) if is_refund else payments.search_defaults(doc)
        try:
            value = float(amount.replace(",", ".")) if amount.strip() else None
            start_d = date.fromisoformat(start) if start else d["start"]
            end_d = date.fromisoformat(end) if end else d["end"]
        except ValueError:
            return HTMLResponse('<p class="bad">Betrag oder Datum ungültig.</p>')
        if start_d is None or end_d is None:
            return HTMLResponse('<p class="bad">Bitte einen Zeitraum angeben.</p>')
        if value is None and not q.strip():
            return HTMLResponse('<p class="bad">Bitte Betrag oder Suchtext angeben.</p>')
        client = make_firefly(settings)
        if client is None:
            return HTMLResponse('<p class="bad">Firefly ist nicht eingerichtet (Einstellungen → Firefly).</p>')
        try:
            found = payments.search(session, doc, client, today(), value, start_d, end_d, q, refund=is_refund)
        except FireflyError as exc:
            return HTMLResponse(f'<p class="bad">Firefly nicht erreichbar: {exc}</p>')
        finally:
            client.close()
        return render(request, "_firefly_search.html", doc=doc, found=found, start=start_d, end=end_d, amount=value,
                      refund=is_refund)

    @app.get("/documents/{doc_id}/link-search", response_class=HTMLResponse)
    def document_link_search(request: Request, doc_id: int, q: str = "", session: Session = Depends(get_session)):
        """Dokument zum Verknüpfen („gehört zu“) suchen: Titel, Absender, Dateiname oder Paperless-ID."""
        from types import SimpleNamespace

        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        current = set(pipeline.link_target(doc))
        near = SimpleNamespace(tx_date=doc.created or today())
        docs = [d for d in receipts.search_documents(session, near, q) if d.id != doc_id and d.id not in current]
        return render(request, "_link_search.html", doc=doc, docs=docs, q=q)

    @app.post("/documents/{doc_id}/links")
    def document_links(doc_id: int, action: str = Form(...), target: str = Form(""), session: Session = Depends(get_session)):
        """Verknüpfung „gehört zu“ vormerken (hinzufügen/entfernen) oder die Vormerkung zurücknehmen.
        Nach Paperless geht das erst über „Für Paperless“."""
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        if action == "reset":
            pipeline.dismiss_changes(doc, settings, ["related"], today())
            return RedirectResponse(f"/documents/{doc_id}?msg={quote('Vorgemerkte Verknüpfungen zurückgenommen')}#links",
                                    status_code=303)
        ids = selection.parse_ids(target)
        if not ids or ids[0] == doc_id:
            return RedirectResponse(f"/documents/{doc_id}?msg={quote('Bitte ein anderes Dokument wählen')}#links", status_code=303)
        other_id = ids[0]
        if action == "add" and (problem := ensure_indexed(session, other_id)):
            return RedirectResponse(f"/documents/{doc_id}?msg={quote(problem)}#links", status_code=303)
        wanted = set(pipeline.link_target(doc))
        wanted = wanted | {other_id} if action == "add" else wanted - {other_id}
        if sorted(wanted) == sorted((doc.paperless_fields or {}).get("related") or []):
            proposed = dict(doc.proposed_fields or {})  # wieder wie in Paperless: Vormerkung entfällt
            proposed.pop("related", None)
            doc.proposed_fields = proposed or None
            doc.writeback_pending = bool(pipeline.pending_changes(doc, settings, today()))
        else:
            pipeline.propose(doc, "related", sorted(wanted))
        other = session.get(Document, other_id)
        name = f"„{other.title}“" if other is not None and other.title else f"#{other_id}"
        verb = "Verknüpfung mit" if action == "add" else "Entfernen der Verknüpfung mit"
        msg = f"{verb} {name} vorgemerkt – übertragen unter „Für Paperless“"
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}#links", status_code=303)

    @app.get("/documents/{doc_id}/refund-docs", response_class=HTMLResponse)
    def document_refund_docs(request: Request, doc_id: int, q: str = "", session: Session = Depends(get_session)):
        """Gutschrift-Dokument suchen (Titel, Absender, Dateiname oder Paperless-ID)."""
        from types import SimpleNamespace

        doc = session.get(Document, doc_id)
        if doc is None or doc.invoice is None:
            raise HTTPException(404)
        near = SimpleNamespace(tx_date=doc.invoice.refunded_on or doc.invoice.invoice_date or doc.created or today())
        docs = [d for d in receipts.search_documents(session, near, q) if d.id != doc_id]
        return render(request, "_refund_docs.html", doc=doc, docs=docs, q=q, doc_amount=payments.doc_amount)

    @app.post("/documents/{doc_id}/refund")
    async def document_refund(request: Request, doc_id: int, session: Session = Depends(get_session)):
        """Rückerstattung zu einer Rechnung: Geldeingang aus Firefly, von Hand eingetragen oder entfernen."""
        doc = session.get(Document, doc_id)
        if doc is None or doc.invoice is None:
            raise HTTPException(404)
        form = await request.form()
        from app.firefly import Transaction

        if form.get("action") == "accept-suggestion" and doc.invoice.refund_suggestion:
            msg = "Gefundene Rückerstattung übernommen – " + payments.accept_refund_suggestion(doc)
        elif form.get("action") == "reject-suggestion":
            payments.reject_refund_suggestion(doc)
            msg = "Vorschlag verworfen – dieser Geldeingang wird nicht wieder vorgeschlagen"
        elif form.get("action") == "clear":
            payments.clear_refund(doc)
            msg = "Rückerstattung entfernt"
        elif form.get("action") == "doc-clear":
            doc.invoice.refund_doc_id = None
            msg = "Gutschrift-Beleg gelöst"
        elif form.get("action") == "doc":
            ids = selection.parse_ids(str(form.get("refund_doc_id") or ""))
            problem = ensure_indexed(session, ids[0]) if ids else "Bitte ein Dokument wählen oder die Paperless-ID eingeben"
            if problem or ids[0] == doc_id:
                msg = problem or "Die Rechnung selbst kann nicht ihre Gutschrift sein"
            else:
                msg = payments.set_refund_doc(session, doc, session.get(Document, ids[0]))
        else:
            try:
                amount = pipeline.coerce("float", str(form.get("amount") or ""))
                day = pipeline.coerce("date", str(form.get("date") or ""))
            except ValueError:
                amount = day = None
            if not amount or day is None:
                return RedirectResponse(f"/documents/{doc_id}?msg={quote('Bitte Betrag und Datum der Rückerstattung angeben')}#refund",
                                        status_code=303)
            tx = None
            if form.get("tx_id"):
                tx = Transaction(journal_id=str(form["tx_id"]), group_id=str(form.get("group_id") or ""), date=day,
                                 amount=amount, counterparty=str(form.get("counterparty") or ""), iban=None,
                                 description="", text="")
            result = payments.set_refund(doc, amount, day, tx)
            msg = f"Rückerstattung {amount:.2f} € vom {day:%d.%m.%Y} gespeichert – {result}".replace(".", ",", 1)
        back = str(form.get("back") or "")
        target = back if back.startswith("/") and not back.startswith("//") else f"/documents/{doc_id}"
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(msg)}#refund", status_code=303)

    @app.post("/documents/{doc_id}/payment")
    async def document_payment_choose(request: Request, doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        from app.firefly import Transaction

        try:
            tx = Transaction(journal_id=str(form["tx_id"]), group_id=str(form["group_id"]),
                             date=date.fromisoformat(str(form["date"])), amount=float(str(form["amount"])),
                             counterparty=str(form.get("counterparty") or ""), iban=str(form.get("iban") or "") or None,
                             description=str(form.get("description") or ""), text="")
        except (KeyError, ValueError):
            raise HTTPException(400, "Buchung unvollständig")
        # ohne Angabe (Formular ohne Skript) alles übernehmen
        take = [t for t in form.getlist("take") if t in payments.TAKE] if "take_sent" in form else payments.TAKE
        if form.get("partial"):
            result, form_fields = payments.add_partial(session, doc, tx)
        else:
            result, form_fields = payments.choose(session, doc, tx, take)
        amount = f"{tx.amount:.2f}".replace(".", ",")
        msg = f"Firefly-Buchung vom {tx.date:%d.%m.%Y} ({amount} €) {result}"
        if request.headers.get("x-requested-with") == "fetch":
            # Seite nicht neu laden: ungespeicherte Eingaben im Formular bleiben erhalten, das Skript setzt die Felder
            return {"msg": msg, "label": f"Buchung vom {tx.date:%d.%m.%Y} ({amount} €)", "saved": doc.review_state != "pending",
                    "tx_id": tx.journal_id, "set": form_fields, "reload": bool(form.get("partial"))}
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}", status_code=303)

    @app.post("/documents/{doc_id}/payment/remove")
    def document_payment_remove(doc_id: int, tx_id: str = Form(...), session: Session = Depends(get_session)):
        """Eine Teilzahlung lösen."""
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        msg = "Teilzahlung gelöst" if payments.remove_partial(session, doc, tx_id) else "Keine solche Zahlung"
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}#firefly", status_code=303)

    @app.post("/documents/{doc_id}/payment/clear")
    def document_payment_clear(request: Request, doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        if doc.kind == "reimbursement":
            rec = doc.reimbursement
            previous = (rec.tx_date.isoformat() if rec and rec.tx_date else None) or \
                ((doc.suggestions or {}).get("_deposit") or {}).get("date")
            date_field = "received_on"
        else:
            previous, date_field = (payments.payment_for(session, doc) or {}).get("date"), "paid_on"
        msg = ("Zuordnung gelöst – diese Buchung wird nicht wieder vorgeschlagen" if payments.clear(session, doc)
               else "Keine Buchung zugeordnet")
        if request.headers.get("x-requested-with") == "fetch":
            # Status/Datum nur zurücksetzen, wenn sie noch aus dieser Buchung stammen
            return {"msg": msg, "previous": previous, "date_field": date_field}
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}#firefly", status_code=303)

    @app.post("/documents/{doc_id}/confirm")
    async def document_confirm(request: Request, doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None or doc.kind not in pipeline.FIELD_TYPES:
            raise HTTPException(404)
        form = dict(await request.form(max_fields=MAX_FORM_FIELDS))
        if doc.kind == "notice" and form.get("contract_id") == "new":  # neue Zahlungspflicht zum Bescheid anlegen
            name = str(form.get("new_obligation") or "").strip() or str(form.get("authority") or "").strip() or doc.title or "Bescheid"
            form["contract_id"] = str(notices.new_obligation(session, name, name).id)
        before = form_values(doc)[0] if doc.review_state == "confirmed" else {}
        before_sources = dict(doc.field_sources or {})
        first_confirmation = doc.review_state == "pending"
        values = pipeline.parse_values(doc.kind, form)
        if first_confirmation:
            learning.record_accuracy(session, doc, doc.kind, values)  # stimmten die Vorschläge?
        pipeline.apply_values(session, doc, doc.kind, values)
        pipeline.record_confirmation(doc, doc.kind, values, before, before_sources)
        if doc.kind == "reimbursement":
            reimbursements.record_confirmed(doc)
        # Aussteller/Anbieter auch als Paperless-Korrespondent vormerken (nur im Companion, Übertragen später)
        party = values.get("issuer") or values.get("provider") or values.get("payer")
        if form.get("set_correspondent") and party:
            # Schreibweise egal (Groß-/Kleinschreibung, Leerzeichen) – vorgemerkt wird der Name wie in Paperless
            simple = lambda n: " ".join(n.lower().split())
            name = next((n for n in metadata.correspondent_names(session) if simple(n) == simple(party)), None)
            if name:
                metadata.apply_value(session, doc, "correspondent", name, source="manual")
        doc.review_state = "confirmed"
        doc.auto_confirmed = False
        payments.record_confirmed_payment(session, doc)
        doc.writeback_pending = True
        request_worker(app)
        if form.get("after") == "next":
            following = next_in_inbox(request, session, doc_id)
            if following is not None:
                return RedirectResponse(f"/documents/{following.id}?msg={quote('Bestätigt – nächstes Dokument')}", status_code=303)
            return RedirectResponse(f"/inbox?msg={quote('Bestätigt – die Inbox ist leer')}", status_code=303)
        target = str(form.get("next") or "/inbox")
        target = target if target.startswith("/") and not target.startswith("//") else "/inbox"
        msg = "Bestätigt" if first_confirmation else "Gespeichert"
        title = f"„{doc.title}“ " if not target.startswith(f"/documents/{doc_id}") else ""
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(title + msg.lower() if title else msg)}",
                                status_code=303)

    @app.post("/documents/{doc_id}/kind")
    def document_kind(request: Request, doc_id: int, kind: str = Form(...), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None or kind not in pipeline.KINDS:
            raise HTTPException(404)
        was_pending = doc.review_state == "pending"
        kept = notices.release_records(session, doc, kind) if kind != doc.kind else []  # Verknüpfungen erhalten
        doc.kind, doc.kind_source = kind, "manual"
        doc.review_state = "none"
        if kind != "other":
            pipeline.queue_now(doc)  # mit der neuen Art neu auswerten – vor der übrigen Warteschlange
            request_worker(app)
            msg = f"Art: {pipeline.KINDS[kind]} – wird neu ausgewertet" + (" · " + " · ".join(kept) if kept else "")
            return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}", status_code=303)
        # Sonstiges: nicht mehr auswerten, angelegte Rechnung/Vertrag/Garantie entfernen (Paperless bleibt unverändert)
        doc.invoice = doc.contract = doc.warranty = doc.reimbursement = doc.notice = None
        msg = f"„{doc.title or doc_id}“ ist jetzt „Sonstiges“ und wird nicht mehr ausgewertet" + (
            " · " + " · ".join(kept) if kept else "")
        if not was_pending:
            return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}", status_code=303)
        following = next_in_inbox(request, session, doc_id)
        if following is None:
            return RedirectResponse(f"/inbox?msg={quote(msg + ' – die Inbox ist leer')}", status_code=303)
        return RedirectResponse(f"/documents/{following.id}?msg={quote(msg + ' – nächstes Dokument')}", status_code=303)

    @app.post("/documents/{doc_id}/reanalyze")
    def document_reanalyze(doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        pipeline.queue_now(doc)
        request_worker(app)
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

    @app.post("/documents/{doc_id}/comment")
    def document_comment(doc_id: int, comment: str = Form(""), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        pipeline.propose(doc, "comment", comment.strip() or None)
        msg = "Kommentar vorgemerkt – unter „Für Paperless“ übernehmen"
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}", status_code=303)

    @app.post("/documents/{doc_id}/summary")
    def document_summary(doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.summary_state = "queued"
        request_worker(app)
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

    @app.post("/documents/{doc_id}/case-from-links")
    def document_case_from_links(doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        case = Case(title=doc.title or f"Vorgang zu #{doc_id}")
        session.add(case)
        session.flush()
        for other_id in [doc_id, *sorted(pipeline.related_ids(session, doc_id))]:
            if session.get(Document, other_id) is not None:
                cases.add_document(session, case, session.get(Document, other_id))
        return RedirectResponse(f"/cases/{case.id}", status_code=303)

    @app.post("/documents/{doc_id}/ignore")
    def document_ignore(doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.kind, doc.kind_source, doc.review_state = "other", "manual", "none"
        doc.contract = doc.invoice = doc.warranty = None
        return RedirectResponse("/inbox", status_code=303)

    @app.post("/documents/{doc_id}/hold")
    def document_hold(doc_id: int, hold: str = Form("1"), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.retention_hold = hold == "1"
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

    @app.post("/documents/{doc_id}/add-to-case")
    def document_add_to_case(doc_id: int, case_id: int = Form(...), session: Session = Depends(get_session)):
        case = session.get(Case, case_id)
        if case is None:
            raise HTTPException(404)
        add_to_case(session, case, doc_id)
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

    @app.post("/documents/{doc_id}/keep-title")
    def document_keep_title(request: Request, doc_id: int, undo: str = Form(""), session: Session = Depends(get_session)):
        """Jetzigen Titel behalten (nie wieder einen Titel vorschlagen) bzw. das wieder zulassen."""
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        if undo:
            dismissed = {k: v for k, v in (doc.meta_dismissed or {}).items() if k != metadata.KEEP_TITLE}
            doc.meta_dismissed = dismissed or None
            metadata.refresh_pending(doc)
            msg = "Titelvorschläge für dieses Dokument wieder zugelassen"
        else:
            metadata.keep_title(session, doc)
            msg = f"Titel „{doc.title}“ bleibt – es wird kein anderer mehr vorgeschlagen"
        if request.headers.get("x-requested-with") == "fetch":
            return {"msg": msg}
        return RedirectResponse(f"/documents/{doc_id}?msg={quote(msg)}#metadata", status_code=303)

    # ------------------------------------------------------------------ Vorschläge einzeln durchgehen

    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request, after: int = 0, msg: str = "", session: Session = Depends(get_session)):
        flt = {k: str(request.query_params.get(k) or "").strip() for k in metadata.FILTER_KEYS}
        rows = metadata.pending_rows(session, "open", **flt, year_mode=settings.year_tags)
        nxt = next(((d, items) for d, items in rows if d.id > after), None) or (rows[0] if rows and after else None)
        position = [d.id for d, _ in rows].index(nxt[0].id) + 1 if nxt else 0
        return render(request, "review.html", current=nxt, total=len(rows), position=position, msg=msg,
                      flt=flt, query=meta_query(flt), META_SOURCES=metadata.SOURCES)

    @app.post("/review/{doc_id}")
    async def review_action(doc_id: int, request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        flt = {k: str(form.get(k) or "") for k in metadata.FILTER_KEYS}
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        action = form.get("action")
        keys = [str(k) for k in form.getlist("item")]
        open_keys = [i["key"] for i in metadata.pending(doc, everything=True) if i["state"] == "open"]
        if action == "accept":
            n = metadata.accept(session, doc, keys, str(form.get("title") or ""))
            msg = f"{n} vorgemerkt"
            if form.get("dismiss_rest"):
                rest = [k for k in open_keys if k not in keys]
                msg += f", {metadata.dismiss(session, doc, rest)} verworfen" if rest else ""
        elif action == "dismiss":
            msg = f"{metadata.dismiss(session, doc, keys or open_keys)} verworfen"
        elif action == "keep_title":
            metadata.keep_title(session, doc)
            query = meta_query(flt)
            msg = f"„{doc.title}“: Titel bleibt, es wird kein anderer mehr vorgeschlagen"
            # dasselbe Dokument erneut zeigen, falls es noch andere Vorschläge hat
            return RedirectResponse(f"/review?{query}{'&' if query else ''}after={doc_id - 1}&msg={quote(msg)}", status_code=303)
        elif action == "skip":
            msg = "übersprungen"
        else:
            raise HTTPException(400)
        query = meta_query(flt)
        return RedirectResponse(f"/review?{query}{'&' if query else ''}after={doc_id}&msg={quote(f'„{doc.title}“: {msg}')}",
                                status_code=303)

    @app.post("/documents/{doc_id}/tax-year")
    def document_tax_year(doc_id: int, tax_year: str = Form(""), back: str = Form(""), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.tax_year = int(tax_year) if tax_year.strip().isdigit() else None
        return RedirectResponse(back if back.startswith("/") else f"/documents/{doc_id}", status_code=303)
