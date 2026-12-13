import hmac
import json
from contextvars import ContextVar
from collections import Counter
import logging
import os
import re
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import case as case_, func, or_, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.middleware.sessions import SessionMiddleware

from app import activity, appsettings, backups, bulk, reserves, cancellations, dunning, localdata, recurring, cases, mqtt, reimbursements, series, help as helptexts, identifiers, learning, paperless_rules, receipts, rules as rule_proposals, rules_create, seriesdocs, notices, deadlines, events, fields, highlight, ics, metadata, notify, payments, pipeline, reminders, retention, selection, tax
from app.config import Settings, get_settings
from app.db import get_session, init_db, release, session_scope
from app.models import Case, CaseDocument, CaseEntry, Contract, Document, Invoice, KeyValue, PaymentMatch, ReceiptCheck, RuleProposal, RetentionLog, RetentionRule, Warranty
from app.firefly import FireflyError, Transaction
from app.paperless import PaperlessClient, PaperlessError
from app.version import Version
from app.worker import Worker, make_firefly, make_ollama, make_paperless

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)
# Viele Haken auf einmal (Für Paperless, Dokumentliste) – Standard des Frameworks wären 1000 Felder
MAX_FORM_FIELDS = 50_000
BASE = Path(__file__).parent
PAGE_CACHE: ContextVar[dict | None] = ContextVar("page_cache", default=None)
PUBLIC_PATHS = ("/login", "/static", "/favicon.ico", "/api/webhook", "/api/faellig", "/api/vertraege", "/calendar.ics", "/health")


def create_app(settings: Settings | None = None, start_worker: bool = True) -> FastAPI:
    settings = settings or get_settings()
    # Werte aus der .env, falls die in der App gespeicherte Zuordnung zurückgesetzt wird
    env_doctypes = {k: getattr(settings, k) for k in ("doctypes_invoice", "doctypes_contract", "doctypes_warranty",
                                                      "doctypes_reimbursement", "doctypes_notice", "doctypes_other", "tax_doctypes")}
    # Werte aus der .env für die übrigen in der App änderbaren Einstellungen
    env_settings = {name: getattr(settings, name) for name in appsettings.FIELDS}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ensure_writable(settings.data_dir)
        init_db(settings.database_url)
        with session_scope() as s:
            retention.seed_defaults(s)
            pipeline.apply_doctype_settings(s, settings)
            appsettings.apply(s, settings)
        settings_changed()
        worker = Worker(settings, version)
        app.state.worker = worker
        # Home Assistant (MQTT): läuft immer mit, verbindet sich aber nur, wenn eingeschaltet
        bridge = mqtt.MqttBridge(settings, sw_version=lambda: (version.current() or {}).get("commit", "")[:7] or None,
                                 on_sync=lambda: (worker.request_sync(), worker.wake.set()), today=today)
        app.state.mqtt = bridge
        worker.on_change = bridge.notify  # nach Abgleich und Zahlungsabgleich neu senden
        if start_worker:
            worker.start()
        bridge.start()
        yield
        await bridge.stop()
        if start_worker:
            worker.stop()

    version = Version(BASE.parent, settings.update_repo, settings.update_check, settings.update_github_token)
    app = FastAPI(title="Paperless Companion", lifespan=lifespan)
    app.state.settings = settings
    app.state.version = version
    templates = Jinja2Templates(directory=BASE / "templates")
    templates.env.filters["d"] = events.fmt_date
    templates.env.filters["eur"] = events.fmt_money
    templates.env.filters["iban"] = lambda v: " ".join((v or "")[i:i + 4] for i in range(0, len(v or ""), 4))

    def fmt_ts(value) -> str:
        """Zeitpunkt (ISO-Text oder datetime, UTC) in lokaler Zeit: 21.10.2026 09:35."""
        if not value:
            return "–"
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(ZoneInfo(settings.timezone)).strftime("%d.%m.%Y %H:%M")

    templates.env.filters["ts"] = fmt_ts
    templates.env.filters["term"] = identifiers.term_label
    templates.env.globals["starts_any"] = lambda path, prefixes: any(path.startswith(p) for p in prefixes if p != "/")
    templates.env.globals.update(page_help=helptexts.page_help, TIPS=helptexts.TIPS, asset_v=asset_version())
    templates.env.globals["tx_links"] = lambda group_id, day: payments.links(settings, group_id, day)

    def payment_of(doc: Document) -> dict | None:
        with session_scope() as s:
            return payments.payment_for(s, s.get(Document, doc.id))

    templates.env.globals["payment_of"] = payment_of
    templates.env.globals["ff_defaults"] = payments.search_defaults
    templates.env.globals["refund_defaults"] = payments.refund_defaults

    def refund_docs_of(doc: Document) -> list:
        with session_scope() as s:
            return [{"id": d.id, "title": d.title, "created": d.created, "amount": payments.doc_amount(d),
                     "correspondent": d.correspondent} for d in payments.refund_doc_suggestions(s, s.get(Document, doc.id))]

    def doc_title(doc_id: int | None) -> str:
        with session_scope() as s:
            d = s.get(Document, doc_id) if doc_id else None
            return (d.title or f"#{doc_id}") if d else f"#{doc_id}"

    def refund_of(doc: Document) -> dict | None:
        """Zu welcher Rechnung gehört dieses Dokument als Gutschrift-Beleg?"""
        with session_scope() as s:
            inv = s.scalar(select(Invoice).where(Invoice.refund_doc_id == doc.id))
            return {"id": inv.document_id, "title": inv.title, "amount": inv.refund_amount} if inv and inv.document_id else None

    def activity_of(doc_id: int) -> list:
        tz = ZoneInfo(settings.timezone)
        with session_scope() as s:
            return [{"at": e.at.replace(tzinfo=timezone.utc).astimezone(tz), "text": e.text, "target": e.target}
                    for e in activity.recent(s, document_id=doc_id, limit=10)]

    templates.env.globals["activity_of"] = activity_of

    def page_cached(name: str, compute):
        """Innerhalb einer Seite nur einmal berechnen (die Buchungslisten rufen das je Serie auf)."""
        cache = PAGE_CACHE.get()
        if cache is None:
            return compute()
        if name not in cache:
            cache[name] = compute()
        return cache[name]

    def contract_series(contract_id: int | None) -> list:
        """Regelmäßige Zahlungen, die zu diesem Vertrag gehören."""
        if not contract_id:
            return []

        def compute():
            with session_scope() as s:
                return recurring.stored(s)

        return [x for x in page_cached("stored", compute) if x.contract_id == contract_id]

    def all_contracts() -> list:
        def compute():
            with session_scope() as s:
                return sorted(({"id": c.id, "label": c.label, "virtual": c.virtual, "notice": c.is_notice}
                               for c in s.scalars(select(Contract))), key=lambda c: c["label"].lower())

        return page_cached("all_contracts", compute)

    templates.env.globals["all_contracts"] = all_contracts

    def excluded_for(series) -> list:
        def compute():
            with session_scope() as s:
                return recurring.excluded(s)

        return recurring.excluded_for_items(page_cached("excluded", compute), series)

    templates.env.globals["contract_series"] = contract_series

    def booking_docs() -> dict:
        """tx_id -> {"doc_id", "title", "state"} – Rechnung/Beleg je Abbuchung für die Buchungslisten."""
        def compute():
            with session_scope() as s:
                known = seriesdocs.tx_documents(s)
                titles = dict(s.execute(select(Document.id, Document.title).where(
                    Document.id.in_({e["doc_id"] for e in known.values()}))).all()) if known else {}
                return {t: {**e, "title": titles.get(e["doc_id"]) or f"#{e['doc_id']}"} for t, e in known.items()}

        return page_cached("booking_docs", compute)

    templates.env.globals["booking_docs"] = booking_docs

    def series_of_doc(doc_id: int) -> list:
        with session_scope() as s:
            return seriesdocs.series_for_doc(s, doc_id)

    templates.env.globals["series_of_doc"] = series_of_doc
    templates.env.globals["excluded_for"] = excluded_for

    def reminder_of(doc: Document) -> dict | None:
        """Zu welcher Rechnung gehört dieses Dokument als Mahnung?"""
        with session_scope() as s:
            inv = dunning.attached(s).get(doc.id)
            return {"url": inv.url, "title": inv.issuer or inv.title} if inv else None

    templates.env.globals["reminder_of"] = reminder_of
    templates.env.globals["refund_docs_of"] = refund_docs_of
    templates.env.globals["refund_of"] = refund_of
    templates.env.globals["doc_title"] = doc_title

    def partial_suggestions_of(doc: Document) -> list:
        with session_scope() as s:
            inv = s.get(Document, doc.id).invoice
            if inv is None:
                return []
            return [{"id": m.id, "date": m.tx_date, "amount": m.amount, "counterparty": m.counterparty, "reasons": m.reasons,
                     "group_id": m.tx_group_id}
                    for m in s.scalars(select(PaymentMatch).where(PaymentMatch.invoice_id == inv.id,
                                                                  PaymentMatch.state == "suggested").order_by(PaymentMatch.tx_date))
                    if m.reasons.startswith(payments.PARTIAL_REASON)]

    templates.env.globals["partial_suggestions_of"] = partial_suggestions_of

    def partials_of(doc: Document) -> list:
        with session_scope() as s:
            return [{"tx_id": m.tx_id, "group_id": m.tx_group_id, "date": m.tx_date, "amount": m.amount,
                     "counterparty": m.counterparty} for m in payments.partial_payments(s, s.get(Document, doc.id).invoice)]

    templates.env.globals["partials_of"] = partials_of
    templates.env.globals.update(HINTS=metadata.HINTS, META_SOURCES=metadata.SOURCES, KINDS=pipeline.KINDS, link_base=settings.paperless_link_base, auth=bool(settings.app_password))

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if settings.app_password and not path.startswith(PUBLIC_PATHS) and not request.session.get("auth"):
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    # Muss nach require_login registriert werden, damit request.session dort verfügbar ist
    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=60 * 60 * 24 * 30, same_site="lax")
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

    @app.middleware("http")
    async def publish_changes(request: Request, call_next):
        """Nach jeder Änderung über die Oberfläche (Rechnungen, Fristen, Erstattungen, Vorschläge) neu an MQTT senden."""
        response = await call_next(request)
        if request.method != "GET" and response.status_code < 400 and (bridge := getattr(app.state, "mqtt", None)):
            bridge.notify()
        return response

    @app.middleware("http")
    async def record_activity(request: Request, call_next):
        """Verlauf: jede Aktion mit ihrer Meldung, dem Dokument und der Seite, auf der du gelandet bist."""
        response = await call_next(request)
        if request.method != "POST" or response.status_code >= 400:
            return response
        try:
            target, text = None, ""
            if response.status_code in (302, 303) and (location := response.headers.get("location")):
                target, text = activity.split_target(location)
            elif response.headers.get("content-type", "").startswith("application/json"):
                body = b"".join([chunk async for chunk in response.body_iterator])
                response = Response(content=body, status_code=response.status_code, headers=dict(response.headers),
                                    media_type="application/json")
                text = str((json.loads(body or b"{}") or {}).get("msg") or "")
            if text or target:
                activity.submit(request.url.path, text, target)
        except Exception as exc:  # noqa: BLE001 – der Verlauf darf nie eine Aktion stören
            log.warning("Verlauf konnte nicht geschrieben werden: %s", exc)
        return response

    @app.middleware("http")
    async def static_revalidate(request: Request, call_next):
        """CSS/JS bei jedem Aufruf kurz prüfen lassen (ETag), Seiten nie zwischenspeichern – nach Updates nie Altes zeigen."""
        response = await call_next(request)
        if request.url.path.startswith("/static/") and request.url.path.endswith((".css", ".js")):
            response.headers["Cache-Control"] = "no-cache"
        elif response.headers.get("content-type", "").startswith("text/html"):
            # Seiten nie aus dem Browser-Speicher zeigen (Handy-Browser holen sonst alte Fassungen samt Skript zurück)
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def today() -> date:
        return datetime.now(ZoneInfo(settings.timezone)).date()

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        with session_scope() as s:
            inbox_count = s.scalar(select(func.count()).select_from(Document).where(Document.review_state == "pending"))
            outgoing = s.scalar(select(func.count()).select_from(Document).where(
                Document.writeback_pending.is_(True) | Document.meta_pending.is_(True)))
            receipts_missing = s.scalar(select(func.count()).select_from(ReceiptCheck).where(ReceiptCheck.state == "missing"))
        token = PAGE_CACHE.set({})  # teure Seitenhelfer (z.B. Belege je Buchung) nur einmal je Seite berechnen
        try:
            return templates.TemplateResponse(request, name, {
                "inbox_count": inbox_count, "outgoing_count": outgoing, "today": today(), "receipts_missing": receipts_missing,
                "update_available": app.state.version.update_available, **ctx,
            })
        finally:
            PAGE_CACHE.reset(token)

    def settings_changed() -> None:
        """Nach Änderungen in der App: abhängige Objekte nachziehen (der Worker verbindet sich selbst neu)."""
        templates.env.globals["link_base"] = settings.paperless_link_base
        version.repo, version.token = settings.update_repo, settings.update_github_token
        version.enabled = settings.update_check and bool(settings.update_repo)

    def check_token(expected: str, given: str | None) -> None:
        if not expected or not given or not hmac.compare_digest(expected, given):
            raise HTTPException(status_code=403, detail="Ungültiges Token")

    # ------------------------------------------------------------------ Login

    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request):
        return render(request, "help.html", PAGES=helptexts.PAGES, GLOSSARY=helptexts.GLOSSARY, STEPS=helptexts.STEPS)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(BASE / "static" / "icons" / "favicon.ico", media_type="image/x-icon")

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return templates.TemplateResponse(request, "login.html", {"error": None})

    @app.post("/login")
    def login(request: Request, password: str = Form(...)):
        if settings.app_password and hmac.compare_digest(password, settings.app_password):
            request.session["auth"] = True
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "login.html", {"error": "Falsches Passwort"}, status_code=401)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # ------------------------------------------------------------------ Seiten

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, session: Session = Depends(get_session)):
        t = today()
        all_events = events.collect(session, t)
        days = max(1, min(int(settings.overview_days or 60), 366))
        upcoming = [e for e in all_events if (e.date - t).days <= days]
        deadlines_only = list(upcoming)  # „Nächste Frist“: nur echte Fristen, keine laufenden Abbuchungen
        if settings.overview_contract_payments:
            upcoming = sorted(upcoming + events.contract_payments(session, t, t + timedelta(days=days)),
                              key=lambda e: e.date)
        open_invoices = session.scalars(select(Invoice).where(Invoice.status == "open")).all()
        stats = {
            "open_sum": round(sum(i.open_amount or 0 for i in open_invoices if i.payment_method != "debit"), 2),
            "open_count": len([i for i in open_invoices if i.payment_method != "debit"]),
            "overdue": len([e for e in all_events if e.type == "overdue"]),
            "fixed_costs": events.monthly_fixed_costs(session),
            "payment_suggestions": len(payments.suggestions(session)),
            "refunds": reimbursements.overview(session, settings),
            "contracts": session.scalar(select(func.count()).select_from(Contract).where(Contract.status == "active")),
            "queued": session.scalar(
                select(func.count()).select_from(Document).where(Document.extraction_state.in_(("queued", "running")))
            ),
        }
        # „Heute zu tun“: was auf dich wartet, je Bereich
        if settings.firefly_enabled:
            receipts.sync_payments(session)
            session.flush()
        meta_open, meta_accepted = metadata.open_counts(session)
        rule_counts = Counter(session.scalars(select(RuleProposal.state)))
        todo = {
            "fields": len(pipeline.documents_with_changes(session, settings, t)),
            "meta_open": meta_open, "meta_accepted": meta_accepted,
            "receipts": receipts.overview(session) if settings.firefly_enabled else None,
            "rules_proposed": rule_counts.get("proposed", 0), "rules_approved": rule_counts.get("approved", 0),
            "next": deadlines_only[0] if deadlines_only else None,
        }
        last_backup = backups.latest(settings)
        backup_warning = None
        if last_backup is None:
            backup_warning = "Es gibt noch keine Sicherung deiner Arbeit im Companion."
        elif (datetime.now() - last_backup.created).days >= 3:
            backup_warning = f"Die letzte Sicherung ist vom {last_backup.created:%d.%m.%Y} – seitdem ist nichts gesichert."
        return render(request, "dashboard.html", events=upcoming, stats=stats, todo=todo, backup_warning=backup_warning,
                      days=days, with_payments=settings.overview_contract_payments)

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

    @app.get("/local-data", response_class=HTMLResponse)
    def local_data(request: Request, msg: str = "", session: Session = Depends(get_session)):
        """Was steht nur im Companion – was müsste ich bei einer Neuinstallation neu machen?"""
        size = sum(f.stat().st_size for f in settings.data_dir.glob("companion.db*") if f.is_file())
        return render(request, "local_data.html", sections=localdata.inventory(session, settings, today()),
                      data_dir=settings.data_dir, db_size=size, msg=msg, backups=backups.all_backups(settings),
                      backup_folder=backups.folder(settings), backup_settings=settings)

    @app.post("/local-data/transfer-all")
    def local_data_transfer_all(session: Session = Depends(get_session)):
        """Alles Vorgemerkte auf einmal nach Paperless übertragen: geänderte Felder und vorgemerkte Metadaten.
        Schreibt nach Paperless – nur auf deinen Klick (mit Rückfrage)."""
        done, errors = 0, []
        paperless = make_paperless(settings, timeout=30)
        try:
            for doc, items in pipeline.documents_with_changes(session, settings, today()):
                roles = [role for role, _, _ in items]
                try:
                    missing = pipeline.approve_changes(paperless, doc, settings, roles, today())
                    done += len(roles) - len(missing)
                    errors += [f"#{doc.id}: Feld „{fields.role_names(settings)[r]}“ fehlt in Paperless" for r in missing]
                except PaperlessError as exc:
                    errors.append(f"#{doc.id}: {exc}")
                session.flush()
        finally:
            paperless.close()
        selected = {doc.id: [i["key"] for i in items]
                    for doc, items in metadata.pending_rows(session, "accepted", year_mode=settings.year_tags)}
        meta_msg = meta_action(session, "transfer", selected) if any(selected.values()) else ""
        msg = f"{done} Feldänderungen übertragen" + (f"; {meta_msg}" if meta_msg else "")
        if errors:
            msg += f". Probleme: {'; '.join(errors[:5])}" + (" – fehlen dem Companion Schreibrechte in Paperless?"
                                                            if any("403" in e for e in errors) else "")
        return RedirectResponse(f"/local-data?msg={quote(msg)}", status_code=303)

    @app.post("/local-data/backup-now")
    def local_data_backup_now():
        made = backups.create(settings, "manuell")
        return RedirectResponse(f"/local-data?msg={quote(f'Sicherung angelegt: {made.name}')}#sicherungen", status_code=303)

    def backup_by_name(name: str):
        found = next((b for b in backups.all_backups(settings) if b.name == name), None)
        if found is None:
            raise HTTPException(404, "Sicherung nicht gefunden")
        return found

    @app.get("/local-data/backups/{name}")
    def local_data_backup_file(name: str):
        found = backup_by_name(name)
        return FileResponse(found.path, filename=found.name, media_type="application/octet-stream")

    @app.post("/local-data/restore/{name}")
    def local_data_restore(name: str):
        found = backup_by_name(name)
        try:
            before = backups.restore(settings, found.path)
        except backups.BackupError as exc:
            return RedirectResponse(f"/local-data?msg={quote(str(exc))}#sicherungen", status_code=303)
        msg = f"Stand vom {found.created:%d.%m.%Y %H:%M} wiederhergestellt – der vorherige Stand ist gesichert als {before.name}"
        return RedirectResponse(f"/local-data?msg={quote(msg)}#sicherungen", status_code=303)

    @app.post("/local-data/restore-upload")
    async def local_data_restore_upload(request: Request):
        import tempfile

        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            return RedirectResponse(f"/local-data?msg={quote('Bitte eine Sicherungsdatei auswählen')}#sicherungen", status_code=303)
        folder = Path(tempfile.mkdtemp(prefix="companion-restore-"))
        target = folder / "upload.db"
        target.write_bytes(await upload.read())
        try:
            before = backups.restore(settings, target)
            msg = f"Sicherung „{upload.filename}“ wiederhergestellt – der vorherige Stand ist gesichert als {before.name}"
        except backups.BackupError as exc:
            msg = f"Nicht wiederhergestellt: {exc}"
        finally:
            target.unlink(missing_ok=True)
            folder.rmdir()
        return RedirectResponse(f"/local-data?msg={quote(msg)}#sicherungen", status_code=303)

    @app.get("/local-data/backup")
    def local_data_backup():
        """Sicherung der Companion-Datenbank herunterladen."""
        import tempfile

        folder = Path(tempfile.mkdtemp(prefix="companion-backup-"))
        target = localdata.backup(settings, folder / f"companion-sicherung-{today().isoformat()}.db")
        return FileResponse(target, filename=target.name, media_type="application/octet-stream",
                            background=BackgroundTask(lambda: (target.unlink(missing_ok=True), folder.rmdir())))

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

    def meta_action(session: Session, action: str, selected: dict[int, list[str]], titles: dict[int, str] | None = None) -> str:
        """Vormerken/Verwerfen/Zurücknehmen nur im Companion; nur „transfer“ schreibt nach Paperless."""
        titles = titles or {}
        docs = {i: d for i in selected if (d := session.get(Document, i)) is not None}
        if action == "accept":
            n = sum(metadata.accept(session, d, selected[i], titles.get(i)) for i, d in docs.items())
            return f"{n} Vorschläge vorgemerkt – noch nicht in Paperless"
        if action == "dismiss":
            return f"{sum(metadata.dismiss(session, d, selected[i]) for i, d in docs.items())} Vorschläge verworfen"
        if action == "withdraw":
            return f"{sum(metadata.withdraw(session, d, selected[i]) for i, d in docs.items())} Vormerkungen zurückgenommen"
        done, errors = 0, []
        paperless = make_paperless(settings, timeout=30)
        try:
            for doc_id, doc in docs.items():
                old_type = doc.document_type
                try:
                    done += len(metadata.transfer(session, paperless, doc, selected[doc_id]))
                except PaperlessError as exc:
                    errors.append(f"#{doc_id}: {exc}")
                    continue
                # Neuer Dokumenttyp kann die Art ändern -> unbestätigte Analyse neu einreihen
                if doc.document_type != old_type and doc.extraction_state == "done" \
                        and doc.review_state != "confirmed" and doc.kind_source not in ("manual", "fields"):
                    doc.extraction_state = "queued"
                    request_worker(app)
        finally:
            paperless.close()
        return f"{done} vorgemerkte Änderungen nach Paperless übertragen" + (f". Probleme: {'; '.join(errors[:5])}" if errors else "")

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

    field_cache: dict = {"at": 0.0, "defs": None, "names": None, "key": None}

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

    @app.post("/system/queue/{action}")
    def system_queue(action: str, session: Session = Depends(get_session)):
        if action == "pause":
            pipeline.kv_set(session, "queue_paused", "1")
            msg = "Warteschlange angehalten – laufende Analyse wird noch beendet"
        elif action == "resume":
            pipeline.kv_set(session, "queue_paused", "0")
            request_worker(app)
            msg = "Warteschlange läuft weiter"
        elif action == "clear":
            msg = f"{pipeline.clear_queue(session)} wartende Aufträge zurückgenommen"
        else:
            raise HTTPException(404)
        return RedirectResponse(f"/system?msg={quote(msg)}", status_code=303)

    @app.post("/system/analyze-known-types")
    def system_analyze_known_types(session: Session = Depends(get_session)):
        docs = pipeline.index_documents_with_known_type(session, settings)
        for doc in docs:
            doc.extraction_state = "queued"
        request_worker(app)
        msg = f"{len(docs)} Dokumente mit bekanntem Dokumenttyp zur Analyse eingereiht"
        return RedirectResponse(f"/system?msg={quote(msg)}", status_code=303)

    @app.post("/system/retry-errors")
    def system_retry_errors(session: Session = Depends(get_session)):
        """Dokumente, deren Analyse mit einem Fehler abgebrochen ist, noch einmal einreihen."""
        docs = list(session.scalars(select(Document).where(Document.extraction_state == "error")))
        for doc in docs:
            doc.extraction_state, doc.extraction_error = "queued", None
        request_worker(app)
        return RedirectResponse(f"/system?msg={quote(f'{len(docs)} Dokumente mit Fehler werden neu analysiert')}", status_code=303)

    @app.post("/system/reanalyze-outdated")
    def system_reanalyze_outdated(session: Session = Depends(get_session)):
        docs = pipeline.outdated_documents(session)
        for doc in docs:
            doc.extraction_state = "queued"
        request_worker(app)
        return RedirectResponse(f"/system?msg={quote(f'{len(docs)} Dokumente werden mit der aktuellen Erkennung neu analysiert')}", status_code=303)

    @app.post("/system/retry-llm")
    def system_retry_llm(session: Session = Depends(get_session)):
        count = pipeline.requeue_llm_errors(session, include_exhausted=True)
        request_worker(app)
        return RedirectResponse(f"/system?msg={quote(f'{count} Dokumente werden mit AI neu analysiert')}", status_code=303)

    @app.post("/system/summaries")
    def system_summaries(session: Session = Depends(get_session)):
        count = 0
        for doc in session.scalars(select(Document).where(Document.summary_state.is_(None), Document.summary.is_(None))):
            if not (doc.paperless_fields or {}).get("summary"):
                doc.summary_state = "queued"
                count += 1
        request_worker(app)
        return RedirectResponse(f"/system?msg={quote(f'{count} Dokumente für die Zusammenfassung eingereiht')}", status_code=303)

    @app.post("/documents/{doc_id}/ignore")
    def document_ignore(doc_id: int, session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.kind, doc.kind_source, doc.review_state = "other", "manual", "none"
        doc.contract = doc.invoice = doc.warranty = None
        return RedirectResponse("/inbox", status_code=303)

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

    # Abbuchungen und Namenslisten einen Tag lang merken (die Buchungssuche lädt sonst jedes Mal Jahre aus Firefly) –
    # auch über Updates und Neustarts (Datei im Datenordner); „neu aus Firefly laden“ leert ihn
    from app import fireflycache

    firefly_cache = fireflycache.for_settings(settings)  # füllt auch der Firefly-Abgleich im Hintergrund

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

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, msg: str = "", session: Session = Depends(get_session)):
        paperless = make_paperless(settings, timeout=10)
        error, diagnosis = None, None
        try:
            names = sorted(paperless.names("document_types").values(), key=str.lower)
            if not names:
                diagnosis = doctype_diagnosis(paperless.current_user())
        except PaperlessError as exc:
            names, error = [], str(exc)
        finally:
            paperless.close()
        if not names:
            # Rückgriff: Typen, die im lokalen Index an Dokumenten stehen
            names = sorted({t for t in session.scalars(select(Document.document_type).distinct()) if t}, key=str.lower)
        counts = {(name or "").lower(): (total, analyzed) for name, total, analyzed in session.execute(
            select(Document.document_type, func.count(),
                   func.sum(case_((Document.extraction_state != "skipped", 1), else_=0))).group_by(Document.document_type)
        )}
        choices = pipeline.doctype_choices(settings)
        # Zugeordnete Typen, die es in Paperless nicht mehr gibt, nur zeigen, solange noch Dokumente sie tragen
        known = {n.lower() for n in names}
        missing = sorted(n for n in set(choices["kinds"]) | set(choices["tax"])
                         if n not in known and counts.get(n, (0, 0))[0]) if not error else []
        rows = [{"name": n, "key": n.lower(), "kind": choices["kinds"].get(n.lower(), ""),
                 "tax": n.lower() in choices["tax"], "count": counts.get(n.lower(), (0, 0)), "missing": n in missing}
                for n in [*names, *missing]]
        overrides = appsettings.stored(session)
        return render(request, "settings.html", rows=rows, error=error, msg=msg, diagnosis=diagnosis,
                      unresolved_tags=pipeline.unresolved_tag_count(session),
                      SECTIONS=appsettings.SECTIONS, CHOICES=appsettings.CHOICES, field_kind=appsettings.kind,
                      settings=settings, overrides=overrides, env_settings=env_settings,
                      stored=pipeline.kv_get(session, "doctype_settings") is not None,
                      index_known_type=len(pipeline.index_documents_with_known_type(session, settings)))

    def doctype_diagnosis(user: dict) -> str:
        """Warum liefert Paperless keine Dokumenttypen? Meist fehlen dem API-Benutzer Leserechte."""
        name = f"„{user['username']}“" if user.get("username") else "des API-Tokens"
        needed = {"view_documenttype": "Dokumenttyp", "view_correspondent": "Korrespondent", "view_tag": "Tag",
                  "view_customfield": "Benutzerdefiniertes Feld"}
        missing = [label for perm, label in needed.items() if perm not in user.get("permissions", [])]
        if user and not user.get("is_superuser") and "Dokumenttyp" in missing:
            return (f"Dem Paperless-Benutzer {name} fehlt das Recht „Anzeigen“ für: {', '.join(missing)}. "
                    "In Paperless unter Einstellungen → Benutzer & Gruppen beim Benutzer (oder seiner Gruppe) "
                    "jeweils „Anzeigen“ setzen.")
        return (f"Paperless hat für den Benutzer {name} keine Dokumenttypen geliefert. Entweder sind keine angelegt, "
                "oder sie gehören einem anderen Benutzer und sind nicht für diesen freigegeben – in Paperless unter "
                "Dokumenttypen beim jeweiligen Typ „Berechtigungen“ den Benutzer bei „Anzeigen“ eintragen "
                "oder den Typ ohne Eigentümer anlegen.")

    @app.post("/settings/app")
    async def settings_app(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        changed, errors = appsettings.save(session, settings, env_settings, form)
        settings_changed()
        labels = [appsettings.FIELDS[n][0] for n in changed]
        msg = f"Gespeichert: {', '.join(labels)}" if labels else "Keine Änderungen"
        if errors:
            msg += ". Nicht übernommen: " + "; ".join(errors)
        if changed:
            app.state.worker.wake.set()
        return RedirectResponse(f"/settings?msg={quote(msg)}#app-settings", status_code=303)

    @app.post("/settings/app/reset")
    def settings_app_reset(name: str = Form(""), session: Session = Depends(get_session)):
        names = appsettings.reset(session, settings, env_settings, [name] if name else None)
        settings_changed()
        msg = f"{len(names)} Einstellungen wieder aus der .env übernommen"
        return RedirectResponse(f"/settings?msg={quote(msg)}#app-settings", status_code=303)

    @app.post("/settings/reindex")
    def settings_reindex(back: str = Form("/settings"), session: Session = Depends(get_session)):
        """Archiv-Index neu einlesen, z.B. nachdem in Paperless Leserechte ergänzt wurden."""
        paperless = make_paperless(settings, timeout=60)
        try:
            total, _ = pipeline.index_sync(session, paperless, settings)
            missing, _ = pipeline.unresolved_tag_count(session)
            msg = f"Archiv-Index neu eingelesen: {total} Dokumente" + (
                f" – {missing} Dokumente haben weiterhin Tags ohne Namen (Leserechte prüfen)" if missing else "")
        except PaperlessError as exc:
            msg = f"Fehler: {exc}"
        finally:
            paperless.close()
        back = back if back in ("/settings", "/paperless-changes", "/system") else "/settings"
        return RedirectResponse(f"{back}?msg={quote(msg)}", status_code=303)

    @app.post("/settings/doctypes")
    async def settings_doctypes(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        names = form.getlist("name")
        kinds = {n: form.get(f"kind:{n}", "") for n in names}
        tax_types = [n for n in names if form.get(f"tax:{n}")]
        changed = pipeline.save_doctype_settings(session, settings, kinds, tax_types)
        requeued = pipeline.requeue_doctypes(session, changed)
        if requeued:
            request_worker(app)
        msg = "Zuordnung gespeichert"
        if requeued:
            msg += f" – {requeued} bereits analysierte Dokumente werden mit der neuen Art neu analysiert"
        return RedirectResponse(f"/settings?msg={quote(msg)}", status_code=303)

    @app.post("/settings/doctypes/reset")
    def settings_doctypes_reset(session: Session = Depends(get_session)):
        item = session.get(KeyValue, "doctype_settings")
        if item:
            session.delete(item)
        for key, value in env_doctypes.items():
            setattr(settings, key, value)
        return RedirectResponse(f"/settings?msg={quote('Zuordnung aus der .env wiederhergestellt')}", status_code=303)

    @app.get("/system", response_class=HTMLResponse)
    def system(request: Request, msg: str = "", session: Session = Depends(get_session)):
        paperless = make_paperless(settings, timeout=5)
        try:
            paperless_status = {"ok": True, "error": None, **paperless.ping()}
        except PaperlessError as exc:
            paperless_status = {"ok": False, "error": str(exc)}
        finally:
            paperless.close()
        ollama_status = None
        if (ollama := make_ollama(settings)) is not None:
            ollama_status = ollama.status()
            ollama.close()
        firefly_status = None
        if (firefly := make_firefly(settings)) is not None:
            try:
                about = firefly.ping()
                firefly_status = {"ok": True, "version": about.get("version", "?")}
            except FireflyError as exc:
                firefly_status = {"ok": False, "error": str(exc)}
            finally:
                firefly.close()
        worker: Worker = app.state.worker
        counts = dict(session.execute(
            select(Document.extraction_state, func.count()).group_by(Document.extraction_state)
        ).all())
        return render(
            request, "system.html", settings=settings, paperless_status=paperless_status,
            ollama_status=ollama_status, firefly_status=firefly_status, counts=counts, msg=msg,
            error_reasons=session.execute(
                select(Document.extraction_error, func.count()).where(Document.extraction_state == "error")
                .group_by(Document.extraction_error).order_by(func.count().desc()).limit(5)).all(),
            last_sync=pipeline.kv_get(session, "last_sync"), channels=notify.channels(settings),
            version=app.state.version.get(), llm_error_count=len(pipeline.documents_with_llm_error(session, True)),
            outdated_count=len(pipeline.outdated_documents(session)), analysis_version=pipeline.ANALYSIS_VERSION,
            queue_paused=pipeline.kv_get(session, "queue_paused") == "1", **activity_context(),
            overview=pipeline.analysis_overview(session, settings),
            payment_summary=payments.summary(session) if settings.firefly_enabled else None,
            summaries_queued=session.scalar(select(func.count()).select_from(Document).where(Document.summary_state == "queued")),
            llm_now=settings.llm_allowed_at(datetime.now(ZoneInfo(settings.timezone)).hour),
        )

    def activity_context() -> dict:
        worker: Worker = app.state.worker
        loaded = None
        if (ollama := make_ollama(settings)) is not None:
            loaded = ollama.loaded()
            ollama.close()
        running_for = None
        if worker.current_since is not None:
            running_for = int(time.monotonic() - worker.current_since)
        return {
            "worker": worker, "activity": list(worker.activity)[:20], "stats": worker.stats,
            "ollama_loaded": loaded, "running_for": running_for, "llm_enabled": settings.llm_enabled,
        }

    @app.get("/system/activity", response_class=HTMLResponse)
    def system_activity(request: Request):
        return templates.TemplateResponse(request, "activity.html", activity_context())

    @app.post("/system/version-check")
    def system_version_check():
        app.state.version.refresh(force=True)
        return RedirectResponse("/system#version", status_code=303)

    @app.post("/system/update")
    def system_update():
        if not settings.update_webhook_url:
            raise HTTPException(400, "UPDATE_WEBHOOK_URL ist nicht gesetzt")
        info = app.state.version.get()
        headers = {}
        if settings.update_webhook_secret:
            headers[settings.update_webhook_header] = settings.update_webhook_secret
        payload = {
            "typ": "update",
            "von": info["current"].get("commit"),
            "auf": (info.get("latest") or {}).get("commit"),
        }
        try:
            response = httpx.post(settings.update_webhook_url, json=payload, headers=headers, timeout=20)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "status": response.status_code, "von": payload["von"]}

    @app.get("/api/version")
    def api_version():
        return app.state.version.get()

    @app.post("/system/sync")
    def system_sync():
        app.state.worker.request_sync()
        return RedirectResponse("/system?msg=Synchronisation+gestartet", status_code=303)

    @app.post("/system/import")
    def system_import(doc_id: int = Form(...), session: Session = Depends(get_session)):
        paperless = make_paperless(settings)
        try:
            pipeline.import_single(session, paperless, doc_id, settings)
        except PaperlessError as exc:
            return RedirectResponse(f"/system?msg={quote(f'Import fehlgeschlagen: {exc}')}", status_code=303)
        finally:
            paperless.close()
        request_worker(app)
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

    @app.post("/system/test-notification")
    def system_test_notification():
        try:
            used = notify.send(settings, "Paperless Companion: Test", "Testnachricht – Benachrichtigungen funktionieren.")
            msg = "Test gesendet über " + ", ".join(used)
        except notify.NotifyError as exc:
            msg = f"Fehler: {exc}"
        return RedirectResponse(f"/system?msg={quote(msg)}", status_code=303)

    @app.post("/system/reminders")
    def system_reminders(session: Session = Depends(get_session)):
        try:
            count = reminders.run(session, settings, today())
            msg = f"{count} Erinnerungen gesendet" if count else "Keine fälligen Erinnerungen"
        except notify.NotifyError as exc:
            msg = f"Fehler: {exc}"
        return RedirectResponse(f"/system?msg={quote(msg)}", status_code=303)

    # ------------------------------------------------------------------ Aufbewahrung

    @app.get("/retention", response_class=HTMLResponse)
    def retention_page(request: Request, msg: str = "", session: Session = Depends(get_session)):
        rules = session.scalars(select(RetentionRule).order_by(RetentionRule.name)).all()
        log_entries = session.scalars(select(RetentionLog).order_by(RetentionLog.at.desc()).limit(50)).all()
        indexed = session.scalar(select(func.count()).select_from(Document))
        return render(
            request, "retention.html", rules=rules, overview=retention.overview(session, today()),
            log_entries=log_entries, msg=msg, indexed=indexed, settings=settings,
            last_index=pipeline.kv_get(session, "last_index_sync"),
            BASIS=retention.BASIS_LABELS, MATCH=retention.MATCH_LABELS,
        )

    @app.post("/retention/rules")
    def retention_rule_save(
        rule_id: int | None = Form(None), name: str = Form(...), match_type: str = Form(...),
        match_value: str = Form(...), years: int = Form(...), basis: str = Form("year_end"),
        session: Session = Depends(get_session),
    ):
        if match_type not in retention.MATCH_LABELS or basis not in retention.BASIS_LABELS or years < 0:
            raise HTTPException(400, "Ungültige Regel")
        rule = session.get(RetentionRule, rule_id) if rule_id else RetentionRule()
        if rule is None:
            raise HTTPException(404)
        rule.name, rule.match_type, rule.match_value = name.strip(), match_type, match_value.strip()
        rule.years, rule.basis = years, basis
        session.add(rule)
        return RedirectResponse("/retention", status_code=303)

    @app.post("/retention/rules/{rule_id}/delete")
    def retention_rule_delete(rule_id: int, session: Session = Depends(get_session)):
        if rule := session.get(RetentionRule, rule_id):
            session.delete(rule)
        return RedirectResponse("/retention", status_code=303)

    @app.post("/retention/index")
    def retention_index(session: Session = Depends(get_session)):
        paperless = make_paperless(settings, timeout=60)
        try:
            total, removed = pipeline.index_sync(session, paperless, settings)
            msg = f"Archiv-Index aktualisiert: {total} Dokumente, {removed} entfernt"
        except PaperlessError as exc:
            msg = f"Fehler: {exc}"
        finally:
            paperless.close()
        return RedirectResponse(f"/retention?msg={quote(msg)}", status_code=303)

    @app.post("/retention/apply")
    async def retention_apply(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        action = form.get("action")
        ids = [int(i) for i in form.getlist("doc") if str(i).isdigit()]
        if not ids or action not in ("tag", "delete", "hold"):
            return RedirectResponse(f"/retention?msg={quote('Keine Dokumente ausgewählt')}", status_code=303)
        if action == "delete" and (not settings.retention_delete_enabled or form.get("confirm") != "LÖSCHEN"):
            return RedirectResponse(
                f"/retention?msg={quote('Löschen nicht bestätigt (LÖSCHEN eintippen) oder deaktiviert')}", status_code=303
            )
        # Nur Dokumente verarbeiten, die laut aktueller Bewertung wirklich fällig sind (außer „behalten“)
        statuses = {s.doc.id: s for s in retention.overview(session, today())["due"]}
        if action != "hold":
            ids = [i for i in ids if i in statuses]
        paperless = make_paperless(settings, timeout=60)
        done, errors = 0, []
        try:
            if action == "tag" and ids:
                paperless.add_tag(ids, settings.retention_tag)
            for doc_id in ids:
                doc = session.get(Document, doc_id)
                if doc is None:
                    continue
                if action == "delete":
                    try:
                        paperless.delete_document(doc_id)
                    except PaperlessError as exc:
                        errors.append(str(exc))
                        continue
                status = statuses.get(doc_id)
                session.add(RetentionLog(
                    document_id=doc.id, title=doc.title, correspondent=doc.correspondent, created=doc.created,
                    action={"tag": "tagged", "delete": "deleted", "hold": "hold"}[action],
                    rule=status.rule.name if status and status.rule else None,
                ))
                if action == "hold":
                    doc.retention_hold = True
                elif action == "delete":
                    session.delete(doc)
                done += 1
        except PaperlessError as exc:
            errors.append(str(exc))
        finally:
            paperless.close()
        verb = {"tag": f"mit Tag „{settings.retention_tag}“ markiert", "delete": "gelöscht", "hold": "dauerhaft behalten"}[action]
        msg = f"{done} Dokumente {verb}" + (f". Fehler: {'; '.join(errors)}" if errors else "")
        return RedirectResponse(f"/retention?msg={quote(msg)}", status_code=303)

    @app.post("/documents/{doc_id}/hold")
    def document_hold(doc_id: int, hold: str = Form("1"), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.retention_hold = hold == "1"
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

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

    @app.post("/documents/{doc_id}/add-to-case")
    def document_add_to_case(doc_id: int, case_id: int = Form(...), session: Session = Depends(get_session)):
        case = session.get(Case, case_id)
        if case is None:
            raise HTTPException(404)
        add_to_case(session, case, doc_id)
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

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

    def add_to_case(session: Session, case: Case, doc_id: int) -> str:
        paperless = make_paperless(settings, timeout=15)
        try:
            try:
                doc = cases.ensure_document(session, paperless, doc_id, settings)
            except PaperlessError as exc:
                return f"Dokument {doc_id} nicht gefunden: {exc}"
            if not cases.add_document(session, case, doc):
                return "Dokument ist bereits im Vorgang"
            if settings.cases_propose_links and settings.field_related:
                session.flush()
                session.refresh(case)
                cases.propose_links(case, doc)
            return ""
        finally:
            paperless.close()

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

    def ensure_indexed(session: Session, doc_id: int) -> str | None:
        """Dokument im lokalen Index sicherstellen (fehlt es, direkt aus Paperless holen). Gibt einen Fehlertext zurück."""
        if session.get(Document, doc_id) is not None:
            return None
        paperless = make_paperless(settings, timeout=30)
        try:
            pipeline.import_single(session, paperless, doc_id, settings)
            session.get(Document, doc_id).extraction_state = "skipped"  # nur in den Index, nicht analysieren
            return None
        except PaperlessError as exc:
            if "404" in str(exc) or "403" in str(exc):
                return (f"Paperless liefert Dokument #{doc_id} nicht: Es gibt die ID nicht oder der Paperless-Benutzer des "
                        "Companion darf es nicht sehen (Berechtigung „Anzeigen“ – siehe paperless_grant_view.py in der Hilfe).")
            return f"Paperless nicht erreichbar: {exc}"
        finally:
            paperless.close()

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

    # ------------------------------------------------------------------ Regeln: Gelerntes und Vorschläge für Paperless

    @app.get("/rules", response_class=HTMLResponse)
    def rules_page(request: Request, msg: str = "", show: str = "open", trigger: str = "",
                   session: Session = Depends(get_session)):
        rule_proposals.refresh(session)
        session.flush()
        # Bestehende Regeln in Paperless (nur lesend) – für „schon vorhanden“, Konflikte und die Anleitungen
        paperless = make_paperless(settings, timeout=15)
        try:
            existing = paperless_rules.load(paperless)
        finally:
            paperless.close()
        coverage = {p.id: paperless_rules.coverage(p, existing) for p in session.scalars(select(RuleProposal))}
        auto_created = 0
        for p in session.scalars(select(RuleProposal).where(RuleProposal.state == "approved")):
            if (coverage.get(p.id) or {}).get("state") == "covered":
                rule_proposals.set_state(p, "created", session)  # in Paperless gefunden -> erledigt
                auto_created += 1
        if auto_created:
            msg = (msg + " · " if msg else "") + f"{auto_created} freigegebene Regeln in Paperless gefunden und als angelegt markiert"
        order = list(rule_proposals.TRIGGERS)
        all_proposals = sorted(session.scalars(select(RuleProposal)),
                               key=lambda p: (order.index(p.trigger or "correspondent"), p.correspondent.lower()))
        proposals = [p for p in all_proposals if not trigger or (p.trigger or "correspondent") == trigger]
        if show == "open":
            proposals = [p for p in proposals if p.state in ("proposed", "approved")]
        elif show in rule_proposals.STATES:
            proposals = [p for p in proposals if p.state == show]
        counts = Counter(p.state for p in all_proposals)
        trigger_counts = Counter(p.trigger or "correspondent" for p in all_proposals if p.state in ("proposed", "approved"))
        docs = rule_proposals.archive(session)
        previews = {p.id: rule_proposals.preview(session, p, docs) for p in proposals}
        mismatch_count = len(rule_proposals.mismatches(session, docs))
        outliers = sum(len(pv["changed"]) + len(pv["conflicts"]) for pv in previews.values())
        objects = {e: {o["name"].lower(): o for o in existing["objects"].get(e, [])} for e in paperless_rules.ENDPOINTS}
        ids = {e: {name: o["id"] for name, o in objs.items()} for e, objs in objects.items()}
        ids_error = "; ".join(existing["errors"]) or None
        trials = {p.id: rule_proposals.trial(session, p, docs) for p in proposals}
        tag_choices = sorted({t for d in docs for t in d["tags"] if not pipeline.is_unresolved_tag(t)}, key=str.lower)
        doctype_choices = sorted({d["document_type"] for d in docs if d["document_type"]}, key=str.lower)
        return render(
            request, "rules.html", msg=msg, show=show, trigger=trigger, proposals=proposals, counts=counts,
            trigger_counts=trigger_counts, STATES=rule_proposals.STATES, TRIGGERS=rule_proposals.TRIGGERS,
            previews=previews, outliers=outliers, rule_label=rule_proposals.label, MATCHING=rule_proposals.MATCHING,
            payload=(lambda p: rule_proposals.api_payload(p, ids, objects, settings.rules_review_tag)) if ids["correspondents"] or ids["tags"] else None,
            coverage=coverage, trials=trials, pl_workflows=paperless_rules.workflows(existing),
            pl_matchings=paperless_rules.matchings(existing),
            objects=objects, review_tag=settings.rules_review_tag, scan=identifiers.progress(session), scan_enabled=settings.text_scan_enabled,
            text_regex=rule_proposals.text_regex, term_label=identifiers.term_label,
            own_terms=sorted(identifiers.own_terms(session)), manual_own=set(json.loads(session.get(KeyValue, identifiers.OWN_KEY).value))
            if session.get(KeyValue, identifiers.OWN_KEY) else set(),
            ids_error=ids_error, similar=rule_proposals.similar_names(session),
            create_enabled=settings.rules_create_enabled, mismatch_count=mismatch_count,
            missing_for=lambda p: rules_create.missing(p, existing["objects"], settings.rules_review_tag),
            profiles=learning.profiles(session), accuracy=learning.accuracy(session), LEARN_FIELDS=learning.FIELDS,
            tag_choices=tag_choices, doctype_choices=doctype_choices, MIN_DOCS=rule_proposals.MIN_DOCS,
            SHARE=int(rule_proposals.SHARE * 100), KEYWORD_SHARE=int(rule_proposals.KEYWORD_SHARE * 100),
            SOURCE_LABELS=pipeline.SOURCE_LABELS,
        )

    @app.get("/rules/fehlzuordnungen", response_class=HTMLResponse)
    def rules_mismatches(request: Request, tag: str = "", jetzt: str = "", ziel: str = "", art: str = "", msg: str = "",
                         session: Session = Depends(get_session)):
        """Gesamtliste über alle Regeln „Korrespondent aus Text“: Dokumente, deren Merkmale zu einem anderen Absender
        passen (bzw. die noch keinen haben) – mit Filtern und Sammelaktionen."""
        items = rule_proposals.mismatches(session)
        counts = {"tag": Counter(t for i in items for t in i["tags"]),
                  "jetzt": Counter(i["correspondent"] or "– ohne –" for i in items),
                  "ziel": Counter(i["candidates"][0]["correspondent"] for i in items)}
        if tag:
            items = [i for i in items if any(t.lower() == tag.lower() for t in i["tags"])]
        if jetzt:
            items = [i for i in items if (i["correspondent"] or "– ohne –") == jetzt]
        if ziel:
            items = [i for i in items if any(c["correspondent"] == ziel for c in i["candidates"])]
        if art in ("conflict", "empty"):
            items = [i for i in items if i["kind"] == art]
        top = lambda c: sorted(c.items(), key=lambda x: (-x[1], x[0].lower()))[:40]  # noqa: E731
        return render(request, "rule_mismatches.html", items=items, msg=msg, tag=tag, jetzt=jetzt, ziel=ziel, art=art,
                      tag_choices=top(counts["tag"]), jetzt_choices=top(counts["jetzt"]), ziel_choices=top(counts["ziel"]),
                      back_url="/rules/fehlzuordnungen?" + urlencode(
                          [(k, v) for k, v in (("tag", tag), ("jetzt", jetzt), ("ziel", ziel), ("art", art)) if v]))

    @app.post("/rules/fehlzuordnungen")
    async def rules_mismatches_act(request: Request, session: Session = Depends(get_session)):
        """Angehakte: den vorgeschlagenen Absender vormerken oder als „passt so“ ausblenden (je Regel)."""
        form = await request.form()
        back = str(form.get("back") or "")
        back = back if back.startswith("/rules/fehlzuordnungen") else "/rules/fehlzuordnungen"
        op = str(form.get("op") or "")
        picks = []
        for raw in form.getlist("pick"):
            doc_id, _, pid = str(raw).partition(":")
            if doc_id.isdigit() and pid.isdigit():
                picks.append((int(doc_id), int(pid)))
        done = 0
        hide: dict[int, list[int]] = {}
        for doc_id, pid in picks:
            proposal, doc = session.get(RuleProposal, pid), session.get(Document, doc_id)
            if proposal is None or doc is None:
                continue
            if op == "fix":
                rule_proposals.set_correspondent(session, doc, proposal.condition)
                done += 1
            elif op == "hide":
                hide.setdefault(pid, []).append(doc_id)
        for pid, doc_ids in hide.items():
            rule_proposals.set_exceptions(session, session.get(RuleProposal, pid), doc_ids, True)
            done += len(doc_ids)
        if not picks:
            msg = "Nichts angehakt"
        elif op == "fix":
            msg = f"Für {done} Dokument{'e' if done != 1 else ''} den passenden Absender vorgemerkt – übertragen unter „Für Paperless“"
        elif op == "hide":
            msg = f"{done} Dokument{'e' if done != 1 else ''} als „passt so“ ausgeblendet – an den Dokumenten ändert sich nichts"
        else:
            msg = "Keine Aktion erkannt"
        return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg={quote(msg)}", status_code=303)

    @app.get("/rules/{proposal_id}/docs", response_class=HTMLResponse)
    def rule_docs(request: Request, proposal_id: int, group: str = "", tag: str = "", msg: str = "",
                  session: Session = Depends(get_session)):
        """Alle Dokumente, die eine Regel betrifft – zum Nachprüfen, am Handy wie am PC."""
        proposal = session.get(RuleProposal, proposal_id)
        if proposal is None:
            raise HTTPException(404)
        pv = rule_proposals.preview(session, proposal)
        trig = proposal.trigger or "correspondent"
        groups = [
            ("matched", "Erkannt" if trig == "content" else "Schon passend", pv["matched"]),
            ("changed", "Ohne Korrespondent – würde erkannt" if trig == "content" else "Abweichend", pv["changed"]),
            ("conflicts", "Anderer Absender" if trig == "content" else "Widersprüche", pv["conflicts"]),
        ]
        if trig == "content":
            groups.append(("missed", "Nicht erkannt", pv["missed"]))
        elif pv.get("suspect"):
            groups.append(("suspect", "Absender fraglich", pv["suspect"]))
        if pv.get("hidden"):
            groups.append(("hidden", "Ausgeblendet", pv["hidden"]))
        current = group if group in {g[0] for g in groups} else next((g[0] for g in groups if g[2]), "matched")
        items = dict((k, v) for k, _, v in groups)[current]
        # Filter nach einem Tag, z.B. nur Dokumente, die noch in der „Inbox“ liegen
        tag_counts = Counter(t for e in items for t in e["tags"])
        if tag:
            items = [e for e in items if any(t.lower() == tag.lower() for t in e["tags"])]
        return render(request, "rule_docs.html", p=proposal, trig=trig, groups=groups, current=current,
                      items=items, rule_label=rule_proposals.label, term_label=identifiers.term_label, msg=msg, tag=tag,
                      tag_choices=sorted(tag_counts.items(), key=lambda x: (-x[1], x[0].lower()))[:30],
                      can_fix=current in ("changed", "conflicts", "suspect"),
                      can_pick=current in ("changed", "conflicts", "suspect", "missed", "hidden"),
                      rule_terms=set(proposal.match_terms or []), correspondents=metadata.correspondent_names(session),
                      back_url="/rules/" + str(proposal_id) + "/docs?" + urlencode(
                          [(k, v) for k, v in (("group", current), ("tag", tag)) if v]))

    @app.post("/rules/{proposal_id}/docs/act")
    async def rule_docs_act(request: Request, proposal_id: int, session: Session = Depends(get_session)):
        """Aktionen direkt an einem Dokument der Regel: „passt so“ ausblenden/wieder einblenden, Merkmal aus der Regel
        entfernen, Merkmal als eigenes markieren, anderen Korrespondenten vormerken. Nichts geht sofort nach Paperless."""
        proposal = session.get(RuleProposal, proposal_id)
        if proposal is None:
            raise HTTPException(404)
        form = await request.form()
        back = str(form.get("back") or "")
        back = back if back.startswith(f"/rules/{proposal_id}/docs") else f"/rules/{proposal_id}/docs"
        op, _, arg = str(form.get("act") or "").partition("|")
        if op in ("hide-many", "unhide-many"):
            ids = [int(i) for i in form.getlist("fix") if str(i).isdigit()]
            rule_proposals.set_exceptions(session, proposal, ids, op == "hide-many")
            if not ids:
                msg = "Nichts angehakt"
            elif op == "hide-many":
                msg = (f"{len(ids)} Dokument{'e' if len(ids) != 1 else ''} als „passt so“ ausgeblendet – an den Dokumenten "
                       "ändert sich nichts (unter „Ausgeblendet“ wieder einblenden)")
            else:
                msg = f"{len(ids)} Dokument{'e' if len(ids) != 1 else ''} wieder eingeblendet"
        elif op in ("hide", "unhide") and arg.isdigit():
            rule_proposals.set_exception(session, proposal, int(arg), op == "hide")
            msg = ("Ausgeblendet – das Dokument bleibt, wie es ist, und erscheint hier nicht mehr (unter „Ausgeblendet“ "
                   "wieder einblenden)") if op == "hide" else "Wieder eingeblendet"
        elif op == "drop" and arg in (proposal.match_terms or []):
            rule_proposals.update(proposal, list(proposal.tags or []), proposal.document_type,
                                  [t for t in proposal.match_terms if t != arg])
            msg = f"„{identifiers.term_label(arg)}“ aus der Regel entfernt – die Regel trifft solche Dokumente nicht mehr"
        elif op == "own" and arg:
            item = session.get(KeyValue, identifiers.OWN_KEY)
            own = set(json.loads(item.value)) if item else set()
            identifiers.set_own_terms(session, identifiers.OWN_KEY, own | {arg})
            for p in session.scalars(select(RuleProposal).where(RuleProposal.trigger == "content")):
                if arg in (p.match_terms or []):
                    p.match_terms = [t for t in p.match_terms if t != arg]
            msg = f"„{identifiers.term_label(arg)}“ ist als eigenes Merkmal markiert und wird bei keiner Regel mehr verwendet"
        elif op == "add" and (proposal.trigger or "") == "content":
            value = " ".join(str(form.get("new_term") or "").split())
            if len(value) < 4:
                msg = "Bitte mindestens 4 Zeichen eingeben (z.B. Firmenname, Vertragsnummer, IBAN)"
            else:
                term = identifiers.classify(value)
                rule_proposals.update(proposal, list(proposal.tags or []), proposal.document_type,
                                      [*(proposal.match_terms or []), term])
                if term.startswith("text:"):
                    identifiers.add_phrase(session, term[5:])
                release(session)  # Paperless-Suche ohne gehaltene Schreibsperre
                paperless = make_paperless(settings, timeout=60)
                try:
                    found = identifiers.mark_found(session, paperless.search_ids(f'"{value}"'), term)
                    msg = (f"{identifiers.term_label(term)} als weiteres Merkmal ergänzt (oder-verknüpft) – in {found} "
                           f"Dokument{'en' if found != 1 else ''} gefunden")
                except PaperlessError as exc:
                    msg = (f"{identifiers.term_label(term)} ergänzt – die Suche in Paperless ging nicht ({exc}); "
                           "neue Dokumente werden trotzdem geprüft")
                finally:
                    paperless.close()
        elif op == "corr" and arg.isdigit():
            doc = session.get(Document, int(arg))
            name = str(form.get(f"corr_{arg}") or "").strip()
            if doc is None or not name:
                msg = "Bitte einen Korrespondenten eintragen"
            else:
                rule_proposals.set_correspondent(session, doc, name)
                msg = f"„{doc.title or doc.id}“: Korrespondent „{name}“ vorgemerkt – übertragen unter „Für Paperless“"
        else:
            msg = "Keine Aktion erkannt"
        return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg={quote(msg)}", status_code=303)

    @app.post("/rules/own-term")
    def rules_own_term(own_term: str = Form(...), undo: str = Form(""), session: Session = Depends(get_session)):
        """Merkmal als „eigen“ markieren (z.B. deine IBAN) – wird nie einem Absender zugeordnet."""
        item = session.get(KeyValue, identifiers.OWN_KEY)
        own = set(json.loads(item.value)) if item else set()
        own = own - {own_term} if undo else own | {own_term}
        identifiers.set_own_terms(session, identifiers.OWN_KEY, own)
        if not undo:
            for p in session.scalars(select(RuleProposal).where(RuleProposal.trigger == "content")):
                if own_term in (p.match_terms or []):
                    p.match_terms = [t for t in p.match_terms if t != own_term]
        msg = f"„{identifiers.term_label(own_term)}“ " + (
            "wird wieder berücksichtigt" if undo else "ist als eigenes Merkmal markiert und wird nie verwendet")
        return RedirectResponse(f"/rules?trigger=content&msg={quote(msg)}#proposals", status_code=303)

    @app.post("/rules/learned")
    def rules_learned(name: str = Form(...), attr: str = Form(...), disabled: str = Form("0"),
                      session: Session = Depends(get_session)):
        learning.set_disabled(session, name, attr, disabled == "1")
        msg = f"„{learning.FIELDS.get(attr, attr)}“ für {name} " + ("abgeschaltet" if disabled == "1" else "wieder aktiv")
        return RedirectResponse(f"/rules?msg={quote(msg)}#learned", status_code=303)

    @app.post("/rules/proposals/{proposal_id}/create")
    def rules_create_in_paperless(proposal_id: int, create_missing: str = Form(""), session: Session = Depends(get_session)):
        """Freigegebene Regel auf deinen Klick in Paperless anlegen (nur wenn in den Einstellungen eingeschaltet)."""
        from app import rules_create

        proposal = session.get(RuleProposal, proposal_id)
        if proposal is None:
            raise HTTPException(404)
        if not settings.rules_create_enabled:
            msg = "Anlegen in Paperless ist ausgeschaltet – unter Einstellungen → Regeln einschalten"
        else:
            client = PaperlessClient(settings.paperless_url, settings.rules_write_token or settings.paperless_token, timeout=30)
            try:
                result = rules_create.create(session, proposal, client, settings.rules_review_tag, create_missing == "1")
            finally:
                client.close()
            msg = result.message
        return RedirectResponse(f"/rules?msg={quote(msg)}#rule-{proposal_id}", status_code=303)

    @app.post("/rules/proposals/{proposal_id}")
    async def rules_proposal(proposal_id: int, request: Request, session: Session = Depends(get_session)):
        proposal = session.get(RuleProposal, proposal_id)
        if proposal is None:
            raise HTTPException(404)
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        action = form.get("action")
        if form.get("own_term") and not action:
            # Manche Browser ignorieren „formaction“ – dann landet „gehört mir“ hier
            return rules_own_term(str(form.get("own_term")), "", session)
        if action == "save":
            rule_proposals.update(proposal, [str(t) for t in form.getlist("tag")], str(form.get("document_type") or ""),
                                  [str(t) for t in form.getlist("term")])
            msg = "Regel geändert – Auswirkung unten neu berechnet"
        elif action == "fix":
            ids = [int(i) for i in form.getlist("fix") if str(i).isdigit()]
            n = rule_proposals.prefill_fixes(session, proposal, ids)
            msg = (f"Für {n} Dokumente vorgemerkt – nur im Companion. Prüfen und übertragen unter „Für Paperless → Vorgemerkt“."
                   if n else "Keine Dokumente ausgewählt")
        elif action in ("approved", "dismissed", "created", "proposed"):
            if action == "proposed":
                proposal.edited = False  # zurück auf den berechneten Vorschlag
            rule_proposals.set_state(proposal, action, session)
            msg = {"approved": "Freigegeben – Testbetrieb läuft ab jetzt mit jedem neuen Dokument; unten steht, wie du die Regel in Paperless anlegst",
                   "dismissed": "Verworfen", "created": "Als in Paperless angelegt markiert",
                   "proposed": "Zurück auf Vorschlag"}[action]
        else:
            msg = "Keine Aktion erkannt – bitte erneut versuchen"
        back = str(form.get("back") or "")
        if back.startswith(f"/rules/{proposal_id}/docs"):  # von der Seite „Dokumente zur Regel“
            return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg={quote(msg)}", status_code=303)
        query = back if back.startswith("show=") or back.startswith("trigger=") else ""
        return RedirectResponse(f"/rules?{query}{'&' if query else ''}msg={quote(msg)}#rule-{proposal_id}", status_code=303)

    def batch_counts(accepted_rows) -> dict[str, dict]:
        """Vorgemerkte Werte je Art: {art: {"items": n, "docs": m}} für die Paket-Übertragung."""
        out = {k: {"items": 0, "docs": 0} for k in BATCH_KINDS}
        for _, items, _ in accepted_rows:
            seen = set()
            for i in items:
                kind = metadata.item_type(i["key"])
                if kind in out:
                    out[kind]["items"] += 1
                    seen.add(kind)
            for kind in seen:
                out[kind]["docs"] += 1
        return out

    @app.get("/paperless-changes", response_class=HTMLResponse)
    def paperless_changes(request: Request, msg: str = "", session: Session = Depends(get_session)):
        flt = {k: str(request.query_params.get(k) or "").strip() for k in metadata.FILTER_KEYS}
        what, source, value = flt["what"], flt["source"], flt["value"]
        doc_flt = {k: flt[k] for k in ("has_tag", "correspondent", "doctype", "q", "series")}
        rows = pipeline.documents_with_changes(session, settings, today())
        names = fields.role_names(settings)
        meta_open, meta_accepted = [], []
        # Zähler für den Filter (über alle offenen Vorschläge, unabhängig vom gewählten Filter)
        counts = {"what": Counter(), "source": Counter(), "tags": Counter(),
                  "doc_tags": Counter(), "correspondents": Counter(), "doctypes": Counter()}
        for doc in session.scalars(select(Document).where(Document.meta_pending.is_(True)).order_by(Document.id)):
            items = metadata.pending(doc)
            if not items:
                doc.meta_pending = False
            if any(i["state"] == "open" for i in items):
                # Auswahllisten für die Dokument-Filter: jetziger Stand in Paperless
                counts["doc_tags"].update(doc.tags or [metadata.NONE])
                counts["correspondents"][doc.correspondent or metadata.NONE] += 1
                counts["doctypes"][doc.document_type or metadata.NONE] += 1
            if not metadata.doc_matches(doc, **doc_flt):
                continue
            for i in items:
                if i["state"] == "open":
                    counts["what"][metadata.item_type(i["key"])] += 1
                    counts["source"][i["source"]] += 1
                    if i["key"].startswith("tag:") and (not source or i["source"] == source):
                        counts["tags"][i["new"]] += 1
            shown = metadata.filter_items(items, what, source, value)
            if flt["check"]:
                shown = [i for i in shown if metadata.questionable(doc, i, settings.year_tags)]
            for state, target in (("accepted", meta_accepted), ("open", meta_open)):
                if hit := [i for i in shown if i["state"] == state]:
                    # übrige Vorschläge desselben Dokuments, die der Filter ausblendet (aufklappbar daneben)
                    keys = {i["key"] for i in hit}
                    target.append((doc, hit, [i for i in items if i["state"] == state and i["key"] not in keys]))
        meta_filter = flt
        # Serien wiederkehrender Dokumente mit offenen Vorschlägen (Karten oben) und fragliche Vormerkungen
        series_open = series.open_counts(session)
        series_cards = [{**s, **series_open[s["id"]]} for s in series.stored(session)["series"] if s["id"] in series_open]
        series_cards.sort(key=lambda s: -s["docs"])
        questionable_count = sum(
            1 for doc in session.scalars(select(Document).where(Document.meta_accepted.is_not(None)))
            for i in metadata.pending(doc) if i["state"] == "accepted" and metadata.questionable(doc, i, settings.year_tags))

        def newest(values):
            values = [v for v in values if v]
            return max(values) if values else None

        last = {
            # jüngster Wert unter den offenen Custom-Field-Vorschlägen
            "fields": newest(pipeline.change_info(d, role)["at"] for d, changes in rows for role, _, _ in changes),
            "analysis": session.scalar(select(func.max(Document.analyzed_at))),
            # jüngster offene Metadaten-Vorschlag und überhaupt zuletzt erstellter Vorschlag
            "meta_open": newest(i["at"] for _, items, _ in meta_open for i in items),
            "meta_any": newest((s or {}).get("at") for s in session.scalars(
                select(Document.meta_suggestion).where(Document.meta_suggestion.is_not(None)))),
        }
        return render(
            request, "paperless_changes.html", rows=rows, last=last, change_info=pipeline.change_info,
            SOURCE_LABELS=pipeline.SOURCE_LABELS, names=names, msg=msg, create_fields=settings.writeback_create_fields,
            meta_open=meta_open, meta_accepted=meta_accepted, meta_filter=meta_filter, meta_counts=counts,
            META_CHOICES=metadata.choices(session), series_cards=series_cards, questionable_count=questionable_count,
            series_name=next((s["name"] for s in series.stored(session)["series"] if s["id"] == flt["series"]), None),
            mq=lambda **changes: meta_query({**flt, **changes}), NONE=metadata.NONE,
            meta_open_count=sum(len(i) for _, i, _ in meta_open), meta_query=meta_query(meta_filter), meta_accepted_count=sum(len(i) for _, i, _ in meta_accepted),
            batch_counts=batch_counts(meta_accepted), BATCH_KINDS=BATCH_KINDS, quality=metadata.quality(session), META_ITEMS=metadata.ITEMS,
            META_SOURCES=metadata.SOURCES, hints=metadata.archive_hints(session), HINTS=metadata.HINTS,
            meta_queued=session.scalar(select(func.count()).select_from(Document).where(Document.meta_state.in_(("queued", "running")))),
            meta_status=pipeline.meta_overview(session), unresolved_tags=pipeline.unresolved_tag_count(session), queue_paused=pipeline.kv_get(session, "queue_paused") == "1",
            llm_now=settings.llm_allowed_at(datetime.now(ZoneInfo(settings.timezone)).hour),
            settings=settings,
        )

    @app.get("/series", response_class=HTMLResponse)
    def series_page(request: Request, msg: str = "", session: Session = Depends(get_session)):
        data = series.stored(session)
        counts = series.open_counts(session)
        return render(request, "series.html", msg=msg, series_list=data["series"], computed_at=data["at"], counts=counts)

    @app.post("/series/refresh")
    def series_refresh(back: str = Form("/series"), session: Session = Depends(get_session)):
        result = series.refresh(session, settings.year_tags, settings.series_auto_accept)
        msg = (f"{result['series']} Serien erkannt, Vorschläge bei {result['changed']} Dokumenten aktualisiert"
               + (f", {result['accepted']} Werte vorgemerkt" if result["accepted"] else ""))
        target = back if back.startswith("/") and not back.startswith("//") else "/series"
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}msg={quote(msg)}", status_code=303)

    @app.get("/series/{series_id}", response_class=HTMLResponse)
    def series_detail(request: Request, series_id: str, session: Session = Depends(get_session)):
        current = next((s for s in series.build(session) if s.id == series_id), None)
        if current is None:
            raise HTTPException(404, "Serie nicht gefunden – evtl. hat sie sich geändert (Serien neu berechnen)")
        members = []
        for doc in reversed(current.members):
            items = [i for i in metadata.pending(doc, everything=True) if i["source"] == "series"]
            members.append((doc, [i for i in items if i["state"] == "open"], [i for i in items if i["state"] == "accepted"]))
        return render(request, "series_detail.html", s=current, members=members,
                      workflow=series.workflow(current.as_dict(), settings.rules_review_tag))

    @app.post("/paperless-changes/meta-backfill")
    def paperless_changes_meta_backfill(session: Session = Depends(get_session)):
        count = pipeline.queue_meta_for_analyzed(session)
        request_worker(app)
        msg = f"{count} bereits analysierte Dokumente für Metadaten-Vorschläge eingereiht"
        return RedirectResponse(f"/paperless-changes?msg={quote(msg)}#metadata", status_code=303)

    # Arten für „In Paketen übertragen“, in der empfohlenen Reihenfolge
    BATCH_KINDS = {"correspondent": "Korrespondenten", "document_type": "Dokumenttypen", "title": "Titel", "tag": "Tags"}

    @app.post("/paperless-changes/meta")
    async def paperless_changes_meta(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        selected: dict[int, list[str]] = {}
        for item in form.getlist("item"):
            doc_id, _, key = str(item).partition(":")
            if doc_id.isdigit() and key:
                selected.setdefault(int(doc_id), []).append(key)
        action = str(form.get("action") or "")
        flt = {k: str(form.get(k) or "") for k in metadata.FILTER_KEYS}
        batch_note = ""
        if action == "transfer_batch":
            # Paket: nur eine Art (z.B. erst alle Korrespondenten) und höchstens N Dokumente auf einmal
            kind = str(form.get("batch_what") or "")
            size = int(str(form.get("batch_size") or "0")) if str(form.get("batch_size") or "").isdigit() else 0
            rows = metadata.pending_rows(session, "accepted", **{**flt, "what": kind}, year_mode=settings.year_tags)
            chosen_rows = rows[:size] if size > 0 else rows
            selected = {doc.id: [i["key"] for i in items] for doc, items in chosen_rows}
            action = "transfer"
            left = sum(len(items) for _, items in rows[len(chosen_rows):])
            label = BATCH_KINDS.get(kind, "alle Arten")
            batch_note = f" (Paket {label}: noch {left} vorgemerkt)" if left else f" (Paket {label}: alles übertragen)"
        if action.endswith("_all"):
            # alle mit dem aktuellen Filter angezeigten (vorgemerkte bzw. offene)
            state = "accepted" if action == "transfer_all" else "open"
            selected = {doc.id: [i["key"] for i in items]
                        for doc, items in metadata.pending_rows(session, state, **flt, year_mode=settings.year_tags)}
            action = action.removesuffix("_all")
        groups = similar_groups(form) if action == "accept" else {}
        if not any(selected.values()) or action not in ("accept", "dismiss", "withdraw", "transfer"):
            msg = "Nichts ausgewählt"
        else:
            # Listen der ähnlichen Dokumente vorher lesen (danach ist der Vorschlag selbst schon vorgemerkt)
            chosen = {f"{d}:{k}" for d, keys in selected.items() for k in keys}
            msg = meta_action(session, action, selected) + batch_note
            extra = 0
            for gid, ref in groups.items():
                if ref in chosen:  # nur Listen unter angehakten Vorschlägen (zugeklappte bleiben außen vor)
                    result = apply_similar(session, form, gid)
                    extra += result[1] if result else 0
            if extra:
                msg += f", dazu {extra} bei ähnlichen Dokumenten"
        query = meta_query(flt)
        return RedirectResponse(f"/paperless-changes?{query}{'&' if query else ''}msg={quote(msg)}#metadata", status_code=303)

    def similar_groups(form) -> dict[str, str]:
        """Aufgeklappte Ähnliche-Listen im Formular: {gid: "dokument:schlüssel"} des Vorschlags darüber."""
        groups = {}
        for name in form.keys():
            if name.startswith("sim_") and name.endswith("_src"):
                gid = name[4:-4]
                groups[gid] = f"{form.get(name)}:{form.get(f'sim_{gid}_key')}"
        return groups

    def apply_similar(session: Session, form, gid: str) -> tuple[dict, int] | None:
        """Wert des Vorschlags für die in der Liste `gid` angehakten Dokumente vormerken (nur im Companion)."""
        src = str(form.get(f"sim_{gid}_src") or "")
        source = session.get(Document, int(src)) if src.isdigit() else None
        key = str(form.get(f"sim_{gid}_key") or "")
        item = next((i for i in metadata.pending(source, everything=True) if i["key"] == key), None) if source else None
        if item is None:
            # schon vorgemerkt? Dann den vorgemerkten Wert verwenden
            accepted = (source.meta_accepted or {}).get(key) if source else None
            if not accepted:
                return None
            item = {"key": key, "label": "Tag" if key.startswith("tag:") else metadata.ITEMS.get(key, key),
                    "new": accepted["value"], "new_tag": bool(accepted.get("new_tag")), "state": "accepted"}
        ids = [int(v) for v in form.getlist(f"sim_{gid}") if str(v).isdigit()]
        if not ids:
            return None
        count = 0
        for doc_id in dict.fromkeys(ids):
            doc = session.get(Document, doc_id)
            if doc is None:
                continue
            title = " ".join(str(form.get(f"sim_{gid}_title_{doc_id}") or "").split()) if key == "title" else ""
            if title:
                # Titel je Dokument (ggf. von dir geändert)
                if any(i["key"] == "title" for i in metadata.pending(doc, everything=True)):
                    count += metadata.accept(session, doc, ["title"], title)
                else:
                    count += metadata.apply_value(session, doc, "title", title,
                                                  source="similar" if title == item["new"] else "manual")
            elif doc_id == source.id:
                count += metadata.accept(session, doc, [key]) if item["state"] == "open" else 0
            else:
                count += metadata.apply_value(session, doc, key, item["new"], item["new_tag"])
        return item, count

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

    @app.post("/paperless-changes/edit")
    async def paperless_changes_edit(request: Request, session: Session = Depends(get_session)):
        """Vorschlag mit eigenem Wert vormerken (Titel, Tag, Korrespondent, Dokumenttyp) – nur im Companion."""
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        gid = str(form.get("edit") or "")
        flt = {k: str(form.get(k) or "") for k in metadata.FILTER_KEYS}
        doc_id = str(form.get(f"edit_{gid}_doc") or "")
        doc = session.get(Document, int(doc_id)) if doc_id.isdigit() else None
        if doc is None:
            msg = "Nichts geändert"
        else:
            msg = f"„{doc.title or doc.id}“: " + metadata.correct(session, doc, str(form.get(f"edit_{gid}_key") or ""),
                                                                  str(form.get(f"edit_{gid}_value") or ""))
        query = meta_query(flt)
        return RedirectResponse(f"/paperless-changes?{query}{'&' if query else ''}msg={quote(msg)}#metadata", status_code=303)

    @app.get("/paperless-changes/similar", response_class=HTMLResponse)
    def paperless_changes_similar(request: Request, doc: int, key: str, gid: str = "0", session: Session = Depends(get_session)):
        """Ähnliche Dokumente zu einem Vorschlag (wird beim Anhaken unter die Zeile geladen)."""
        source = session.get(Document, doc)
        if source is None:
            raise HTTPException(404)
        item = next((i for i in metadata.pending(source, everything=True) if i["key"] == key), None)
        if item is None:
            return HTMLResponse('<p class="similar-empty muted"><small>Dieser Vorschlag ist nicht mehr offen.</small></p>')
        result = metadata.similar(session, source, key, item["new"])
        return render(request, "_similar.html", src=source, it=item, gid=re.sub(r"\W", "", gid) or "0", **result)

    @app.post("/paperless-changes/similar")
    async def paperless_changes_similar_apply(request: Request, session: Session = Depends(get_session)):
        """Den Wert eines Vorschlags für ausgewählte ähnliche Dokumente vormerken (nur im Companion)."""
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        flt = {k: str(form.get(k) or "") for k in metadata.FILTER_KEYS}
        result = apply_similar(session, form, str(form.get("sim_group") or ""))
        if result is None:
            msg = "Nichts ausgewählt"
        else:
            item, count = result
            what = "Titel" if item["key"] == "title" else f"{item['label']} „{item['new']}“"  # Titel: je Dokument eigener
            msg = f"{what} für {count} {'Dokument' if count == 1 else 'Dokumente'} vorgemerkt – noch nichts in Paperless geändert"
        query = meta_query(flt)
        return RedirectResponse(f"/paperless-changes?{query}{'&' if query else ''}msg={quote(msg)}#metadata", status_code=303)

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

    def meta_query(flt: dict) -> str:
        from urllib.parse import urlencode

        return urlencode({k: v for k, v in flt.items() if v})

    @app.post("/paperless-changes")
    async def paperless_changes_apply(request: Request, session: Session = Depends(get_session)):
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        action = form.get("action")
        selected: dict[int, list[str]] = {}
        for item in form.getlist("change"):
            doc_id, _, role = str(item).partition(":")
            if doc_id.isdigit() and role in fields.ROLES:
                selected.setdefault(int(doc_id), []).append(role)
        if not selected or action not in ("approve", "dismiss"):
            return RedirectResponse(f"/paperless-changes?msg={quote('Nichts ausgewählt')}", status_code=303)
        done, errors = 0, []
        paperless = make_paperless(settings, timeout=30) if action == "approve" else None
        try:
            for doc_id, roles in selected.items():
                doc = session.get(Document, doc_id)
                if doc is None:
                    continue
                if action == "dismiss":
                    pipeline.dismiss_changes(doc, settings, roles, today())
                    done += len(roles)
                    continue
                try:
                    missing = pipeline.approve_changes(paperless, doc, settings, roles, today())
                    done += len(roles) - len(missing)
                    errors += [f"#{doc_id}: Feld „{fields.role_names(settings)[r]}“ fehlt in Paperless" for r in missing]
                except PaperlessError as exc:
                    errors.append(f"#{doc_id}: {exc}")
                session.flush()
        finally:
            if paperless:
                paperless.close()
        verb = "in Paperless übernommen" if action == "approve" else "verworfen"
        msg = f"{done} Änderungen {verb}" + (f". Probleme: {'; '.join(errors[:5])}" if errors else "")
        return RedirectResponse(f"/paperless-changes?msg={quote(msg)}", status_code=303)

    # ------------------------------------------------------------------ Steuer

    @app.get("/tax", response_class=HTMLResponse)
    def tax_page(request: Request, year: int | None = None, session: Session = Depends(get_session)):
        years = tax.available_years(session, settings)
        if year is None:
            year = today().year - 1 if (today().year - 1) in years or not years else years[0]
        items = tax.collect(session, year, settings)
        return render(
            request, "tax.html", year=year, years=sorted(set(years) | {year}, reverse=True),
            groups=tax.grouped(items), count=len(items), excluded=tax.excluded(session, settings), settings=settings,
        )

    @app.get("/tax/export")
    def tax_export(year: int, session: Session = Depends(get_session)):
        items = tax.collect(session, year, settings)
        if not items:
            raise HTTPException(404, f"Keine steuerrelevanten Dokumente für {year}")
        buffer = tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024, dir=settings.data_dir)
        paperless = make_paperless(settings, timeout=120)
        try:
            tax.build_zip(items, year, paperless, buffer)
        finally:
            paperless.close()
        buffer.seek(0)
        return StreamingResponse(
            iter(lambda: buffer.read(64 * 1024), b""),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="Steuer_{year}.zip"'},
            background=BackgroundTask(buffer.close),
        )

    @app.post("/documents/{doc_id}/tax-year")
    def document_tax_year(doc_id: int, tax_year: str = Form(""), back: str = Form(""), session: Session = Depends(get_session)):
        doc = session.get(Document, doc_id)
        if doc is None:
            raise HTTPException(404)
        doc.tax_year = int(tax_year) if tax_year.strip().isdigit() else None
        return RedirectResponse(back if back.startswith("/") else f"/documents/{doc_id}", status_code=303)

    # ------------------------------------------------------------------ API

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/webhook/paperless")
    async def webhook(request: Request, token: str | None = None, session: Session = Depends(get_session)):
        check_token(settings.webhook_token, token or request.headers.get("X-Companion-Token"))
        payload: dict = {}
        if "json" in request.headers.get("content-type", ""):
            payload = await request.json()
        else:
            payload = dict(await request.form(max_fields=MAX_FORM_FIELDS)) or dict(request.query_params)
        doc_id = extract_doc_id(payload)
        if doc_id is None:
            # Ohne ID: einfach eine Synchronisation anstoßen
            app.state.worker.request_sync()
            return {"status": "sync_requested"}
        paperless = make_paperless(settings)
        try:
            pipeline.import_single(session, paperless, doc_id, settings)
        except PaperlessError as exc:
            raise HTTPException(502, str(exc)) from exc
        finally:
            paperless.close()
        request_worker(app)
        return {"status": "queued", "document": doc_id}

    @app.get("/calendar.ics")
    def calendar(token: str | None = None, session: Session = Depends(get_session)):
        check_token(settings.ics_token, token)
        body = ics.render(events.collect(session, today()), settings.paperless_link_base)
        return Response(body, media_type="text/calendar; charset=utf-8")

    def api_denied(request: Request, token: str):
        """Schnittstellen für das Firefly Dashboard: API_TOKEN per „Authorization: Bearer …“ oder ?token=…
        Gibt eine 403-Antwort zurück oder None, wenn alles stimmt."""
        from fastapi.responses import JSONResponse

        if not settings.api_token:
            return JSONResponse({"fehler": "Schnittstelle nicht eingerichtet (API_TOKEN fehlt)"}, status_code=403)
        header = request.headers.get("authorization", "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else token
        if not given or not hmac.compare_digest(settings.api_token, given):
            return JSONResponse({"fehler": "Ungültiges Token"}, status_code=403)
        return None

    @app.get("/api/faellig")
    def api_due(request: Request, tage: int = 60, token: str = "", ohne_datum: str = "",
                session: Session = Depends(get_session)):
        """Anstehende Zahlungen als JSON (nur lesend) – z.B. für das Firefly Dashboard.
        `ohne_datum=1`: auch offene Rechnungen ohne Fälligkeit (mit `faellig: null`)."""
        from fastapi.responses import JSONResponse

        from app import api

        if denied := api_denied(request, token):
            return denied
        undated = ohne_datum.strip().lower() in ("1", "true", "ja", "yes")
        return JSONResponse(api.due_payload(session, today(), tage, settings.timezone, undated),
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/vertraege")
    def api_contracts(request: Request, token: str = "", session: Session = Depends(get_session)):
        """Laufende Verträge, Abos und Zahlungspflichten als JSON (nur lesend) – z.B. für das Firefly Dashboard."""
        from fastapi.responses import JSONResponse

        from app import api

        if denied := api_denied(request, token):
            return denied
        return JSONResponse(api.contracts_payload(session, today(), settings.timezone),
                            headers={"Cache-Control": "no-store"})

    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)  # auch Fehler des Frameworks (z.B. zu großes Formular) lesbar
    async def http_error(request: Request, exc: StarletteHTTPException):
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception):
        import html
        import traceback

        log.exception("Fehler bei %s %s", request.method, request.url.path)
        lines = traceback.format_exception(exc)
        where = next((ln.strip() for ln in reversed(lines) if 'File "' in ln and "/app/" in ln), "")
        body = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                f"<title>Fehler</title><body style='font-family:system-ui;max-width:46rem;margin:2rem auto;padding:0 1rem'>"
                f"<h1>Da ist etwas schiefgegangen</h1><p>Es wurde nichts nach Paperless geschrieben, die Aktion wurde nicht gespeichert.</p>"
                f"<p><strong>{html.escape(type(exc).__name__)}:</strong> {html.escape(str(exc))[:500]}</p>"
                f"<p><small>{html.escape(request.method)} {html.escape(request.url.path)}<br>{html.escape(where)}</small></p>"
                f"<p>Die vollständige Meldung steht im Log: <code>docker logs --tail 80 paperless-companion</code></p>"
                f"<p><a href='javascript:history.back()'>← Zurück</a> · <a href='/'>Übersicht</a></p></body>")
        return HTMLResponse(body, status_code=500)

    return app


def ensure_writable(data_dir: Path) -> None:
    """Bricht mit einer verständlichen Meldung ab, wenn der Datenordner nicht beschreibbar ist."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".schreibtest"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        raise RuntimeError(
            f"Datenordner {data_dir} ist nicht beschreibbar ({exc.strerror}). "
            f"Der Companion läuft als UID {os.getuid()}. Auf dem Docker-Host z.B. "
            "`sudo chown -R 1000:1000 ./data` ausführen und den Container neu starten."
        ) from exc


def request_worker(app: FastAPI) -> None:
    worker = getattr(app.state, "worker", None)
    if worker is not None:
        worker.wake.set()


def extract_doc_id(payload: dict) -> int | None:
    for key in ("doc_id", "document_id", "id"):
        value = payload.get(key)
        if value is not None and str(value).isdigit():
            return int(value)
    for key in ("doc_url", "url", "document_url"):
        if value := payload.get(key):
            if m := re.search(r"/documents/(\d+)", str(value)):
                return int(m.group(1))
    return None


def asset_version() -> str:
    """Kurzer Hash über CSS/JS – ändert sich mit jedem Update und erzwingt so das Neuladen im Browser."""
    import hashlib

    digest = hashlib.sha1()
    for path in sorted((BASE / "static").glob("*.[cj]s*")):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def field_badges(doc: Document, from_record: bool) -> dict:
    """Herkunft je Formularfeld: gespeicherte Herkunft bzw. die der Vorschläge."""
    sugg = {k: v for k, v in (doc.suggestions or {}).items() if isinstance(v, dict) and not k.startswith("_")}
    if not from_record:
        return {k: {"source": v.get("source"), "confidence": v.get("confidence"), "confirmed": False} for k, v in sugg.items()}
    badges = dict(doc.field_sources or {})
    if doc.review_state == "pending":
        # in der Inbox zählen aktuelle Vorschläge aus Firefly (Formular ist damit vorbelegt)
        badges.update({k: {**v, "confirmed": False} for k, v in sugg.items() if v.get("source") == "firefly"})
    return badges


QUICK_FIELDS = {  # was auf der Inbox-Karte angezeigt wird (Feld, Bezeichnung)
    "invoice": [("issuer", ""), ("amount", ""), ("due_date", "fällig"), ("paid_on", "bezahlt")],
    "contract": [("provider", ""), ("monthly_cost", "€/Monat"), ("start_date", "ab"), ("end_date", "bis")],
    "warranty": [("product", ""), ("purchase_date", "gekauft"), ("months", "Monate")],
    "reimbursement": [("payer", ""), ("amount", ""), ("statement_date", "vom")],
}


def quick_check(doc: Document) -> tuple[dict, list[str]]:
    """Werte für die Sammelbestätigung und was dafür noch fehlt."""
    values = pipeline.parse_values(doc.kind, form_values(doc)[0])
    missing = []
    if doc.kind == "invoice":
        if values.get("amount") is None:
            missing.append("Betrag")
        settled = values.get("payment_method") == "debit" or values.get("status") == "paid"
        if not settled and values.get("due_date") is None:
            missing.append("Fälligkeit")
    elif doc.kind == "contract":
        if not (values.get("name") or values.get("provider")):
            missing.append("Anbieter")
        if values.get("start_date") is None and values.get("end_date") is None:
            missing.append("Beginn oder Laufzeitende")
    elif doc.kind == "warranty":
        if values.get("purchase_date") is None:
            missing.append("Kaufdatum")
    elif doc.kind == "reimbursement":
        if values.get("amount") is None:
            missing.append("Betrag")
    return values, missing


def form_values(doc: Document) -> tuple[dict, bool]:
    """Formularwerte: gespeicherter Datensatz, sonst Vorschläge."""
    record = {"invoice": doc.invoice, "contract": doc.contract, "warranty": doc.warranty,
              "reimbursement": doc.reimbursement, "notice": doc.notice}.get(doc.kind)
    if record is None:
        return pipeline.suggestion_values(doc), False
    values = {name: getattr(record, name, None) for name in pipeline.FIELD_TYPES[doc.kind]}
    if doc.review_state == "pending":
        # Aus Firefly vorbelegte Werte auch dann zeigen, wenn es schon einen Datensatz gibt
        for name, item in (doc.suggestions or {}).items():
            if isinstance(item, dict) and item.get("source") == "firefly" and name in values:
                values[name] = pipeline.coerce(pipeline.FIELD_TYPES[doc.kind][name], item.get("value"))
    if doc.kind == "invoice":
        values["warranty_enabled"] = doc.warranty is not None
        values["warranty_months"] = doc.warranty.months if doc.warranty else None
    return values, True


app = create_app()
