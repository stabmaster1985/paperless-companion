"""System, Einstellungen, Aufbewahrung, Hilfe, Steuer-Export, Kalender und Schnittstellen.

Aus app/main.py ausgelagert; `register` hängt die Seiten an die App. Gemeinsame Helfer aus
`create_app` (z.B. render, today, settings) kommen über `ctx`."""

import hmac
import tempfile
import time
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import case as case_, func, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
import httpx

from app import appsettings, events, help as helptexts, ics, notify, payments, pipeline, reminders, retention, tax
from app.db import get_session
from app.firefly import FireflyError
from app.models import Document, KeyValue, RetentionLog, RetentionRule
from app.paperless import PaperlessError
from app.worker import make_firefly, make_ollama, make_paperless, Worker
from app.main import MAX_FORM_FIELDS, extract_doc_id, request_worker


def register(app, ctx):
    render = ctx.render
    settings = ctx.settings
    settings_changed = ctx.settings_changed
    templates = ctx.templates
    today = ctx.today

    # Werte aus der .env, falls die in der App gespeicherte Zuordnung zurückgesetzt wird
    env_doctypes = {k: getattr(settings, k) for k in ("doctypes_invoice", "doctypes_contract", "doctypes_warranty",
                                                      "doctypes_reimbursement", "doctypes_notice", "doctypes_other", "tax_doctypes")}
    # Werte aus der .env für die übrigen in der App änderbaren Einstellungen
    env_settings = {name: getattr(settings, name) for name in appsettings.FIELDS}

    def check_token(expected: str, given: str | None) -> None:
        if not expected or not given or not hmac.compare_digest(expected, given):
            raise HTTPException(status_code=403, detail="Ungültiges Token")

    # ------------------------------------------------------------------ Login

    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request):
        return render(request, "help.html", PAGES=helptexts.PAGES, GLOSSARY=helptexts.GLOSSARY, STEPS=helptexts.STEPS)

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
