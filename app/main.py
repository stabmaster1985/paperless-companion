import hmac
import json
from contextvars import ContextVar
from collections import Counter
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app import activity, appsettings, backups, dunning, recurring, cases, mqtt, reimbursements, help as helptexts, identifiers, receipts, seriesdocs, events, metadata, payments, pipeline, retention
from app.config import Settings, get_settings
from app.db import get_session, init_db, session_scope
from app.models import Case, Contract, Document, Invoice, PaymentMatch, ReceiptCheck, RuleProposal
from app.paperless import PaperlessError
from app.version import Version
from app.worker import Worker, make_paperless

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

    field_cache: dict = {"at": 0.0, "defs": None, "names": None, "key": None}

    # Abbuchungen und Namenslisten einen Tag lang merken (die Buchungssuche lädt sonst jedes Mal Jahre aus Firefly) –
    # auch über Updates und Neustarts (Datei im Datenordner); „neu aus Firefly laden“ leert ihn
    from app import fireflycache

    firefly_cache = fireflycache.for_settings(settings)  # füllt auch der Firefly-Abgleich im Hintergrund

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

    def meta_query(flt: dict) -> str:
        from urllib.parse import urlencode

        return urlencode({k: v for k, v in flt.items() if v})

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

    # Seiten und Aktionen der einzelnen Bereiche (app/routes/*); gemeinsame Helfer von oben gehen über `ctx` mit
    from types import SimpleNamespace

    from app import routes

    ctx = SimpleNamespace(**locals())
    for area in routes.areas():
        area.register(app, ctx)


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
    """Kurzer Hash über CSS/JS und Icons – ändert sich mit jedem Update und erzwingt so das Neuladen im Browser
    (auch das Home-Bildschirm-Icon auf dem iPhone)."""
    import hashlib

    digest = hashlib.sha1()
    for path in sorted([*(BASE / "static").glob("*.[cj]s*"), *(BASE / "static" / "icons").glob("*")]):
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
