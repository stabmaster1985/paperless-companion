"""Für Paperless: Vorschläge, Regeln, Serien und „Nur im Companion“.

Aus app/main.py ausgelagert; `register` hängt die Seiten an die App. Gemeinsame Helfer aus
`create_app` (z.B. render, today, settings) kommen über `ctx`."""

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app import backups, fields, identifiers, learning, localdata, metadata, paperless_rules, pipeline, rules as rule_proposals, rules_create, series
from app.db import get_session, release
from app.models import Document, KeyValue, RuleProposal
from app.paperless import PaperlessClient, PaperlessError
from app.worker import make_paperless
from app.main import MAX_FORM_FIELDS, request_worker


def register(app, ctx):
    meta_action = ctx.meta_action
    meta_query = ctx.meta_query
    render = ctx.render
    settings = ctx.settings
    today = ctx.today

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
            inbox_tag=next((t for d in docs for t in d["tags"] if t.lower() == "inbox"), None),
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

    @app.get("/rules/probe", response_class=HTMLResponse)
    def rules_probe(request: Request, nur_angelegt: str = "", umfang: str = "", gruppe: str = "", tag: str = "", msg: str = "",
                    session: Session = Depends(get_session)):
        """Probe: Wie würden alle angelegten (und freigegebenen) Regeln zusammen die vorhandenen Dokumente einstufen?
        Nur lesend – Paperless wendet Regeln ohnehin nur auf neu eingehende Dokumente an. Mit `tag` z.B. nur die Inbox."""
        docs = rule_proposals.archive(session)
        tag_counts = Counter(t for d in docs for t in d["tags"])
        umfang = "angelegt" if nur_angelegt else (umfang if umfang in rule_proposals.PROBE_SCOPES else "freigegeben")
        result = rule_proposals.probe(session, scope=umfang, docs=docs, tag=tag.strip())
        # Zuordnungen in Paperless, die nicht aus diesen Regeln stammen (kann die Probe nicht nachrechnen)
        targets = set()
        for p in session.scalars(select(RuleProposal).where(RuleProposal.state.in_(rule_proposals.PROBE_SCOPES[umfang]))):
            if (p.trigger or "correspondent") == "content":
                targets.add(("Korrespondent", (p.condition or "").lower()))
            elif p.trigger == "keyword":
                targets |= {("Tag", t.lower()) for t in p.tags or []}
                if p.document_type:
                    targets.add(("Dokumenttyp", p.document_type.lower()))
        paperless = make_paperless(settings, timeout=15)
        try:
            existing = paperless_rules.load(paperless)
        finally:
            paperless.close()
        foreign = [m for m in paperless_rules.matchings(existing) if (m["kind"], m["name"].lower()) not in targets]
        if gruppe not in rule_proposals.PROBE_GROUPS:
            # bei einem Tag (z.B. Inbox) geht es ums Einsortieren: zuerst, was die Regeln ergänzen würden
            order = ("fills", "ambiguous", "differs") if tag.strip() else ("ambiguous", "differs", "fills")
            gruppe = next((k for k in order if result["groups"][k]), "ok")
        inbox = next((t for t in tag_counts if t.lower() == "inbox"), None)
        query = lambda **kw: urlencode([(k, v) for k, v in {"umfang": umfang, "tag": tag,  # noqa: E731
                                                            "gruppe": gruppe, **kw}.items() if v])
        return render(request, "rule_probe.html", r=result, gruppe=gruppe, GROUPS=rule_proposals.PROBE_GROUPS,
                      umfang=umfang, SCOPES=rule_proposals.PROBE_SCOPE_LABELS, foreign=foreign, pl_errors="; ".join(existing["errors"]),
                      term_label=identifiers.term_label, tag=tag.strip(), inbox=inbox, msg=msg, query=query,
                      tag_choices=sorted(tag_counts.items(), key=lambda x: (-x[1], x[0].lower()))[:60])

    @app.post("/rules/probe")
    async def rules_probe_apply(request: Request, session: Session = Depends(get_session)):
        """Angehakte aus „würde ergänzen“/„weicht ab“: das, was die Regeln setzen würden, vormerken (nur im Companion)."""
        form = await request.form(max_fields=MAX_FORM_FIELDS)
        ids = [int(v) for v in form.getlist("pick") if str(v).isdigit()]
        umfang, tag, gruppe = str(form.get("umfang") or ""), str(form.get("tag") or ""), str(form.get("gruppe") or "")
        umfang = umfang if umfang in rule_proposals.PROBE_SCOPES else "freigegeben"
        n = rule_proposals.apply_probe(session, ids, scope=umfang, tag=tag) if ids else 0
        msg = (f"Für {n} Dokument{'e' if n != 1 else ''} vorgemerkt, was die Regeln setzen würden – übertragen unter „Für Paperless“"
               if ids else "Nichts angehakt")
        query = urlencode([(k, v) for k, v in (("umfang", umfang), ("tag", tag), ("gruppe", gruppe), ("msg", msg)) if v])
        return RedirectResponse(f"/rules/probe?{query}", status_code=303)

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
