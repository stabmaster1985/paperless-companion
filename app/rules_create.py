"""Freigegebene Regel auf Knopfdruck in Paperless anlegen – nur, wenn in den Einstellungen eingeschaltet.

Gesendet wird genau der API-Inhalt, den die Regel-Seite zur Kontrolle zeigt (rules.api_payload):
- Korrespondent/Dokumenttyp → neuer Workflow (POST /api/workflows/)
- Korrespondent aus Text → Zuordnung am Korrespondenten (PATCH: regulärer Ausdruck)
- Stichwort → Zuordnung an Tags/Dokumenttyp (PATCH: „Irgendein Wort“)
Fehlende Tags, Korrespondenten oder Dokumenttypen werden gemeldet – oder auf Wunsch mit angelegt (ohne Zuordnung).
Nie automatisch: Nur der Klick auf „In Paperless anlegen“ löst das aus.
"""

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app import paperless_rules
from app import rules as rule_proposals
from app.models import RuleProposal
from app.paperless import PaperlessClient, PaperlessError

LABELS = {"tags": "Tag", "correspondents": "Korrespondent", "document_types": "Dokumenttyp"}


@dataclass
class Result:
    ok: bool
    message: str
    created_objects: list[str] = field(default_factory=list)


def required(proposal: RuleProposal, review_tag: str = "") -> dict[str, list[str]]:
    """Welche Paperless-Objekte braucht die Regel? {endpoint: [Namen]}"""
    trigger = proposal.trigger or "correspondent"
    condition = proposal.condition or proposal.correspondent
    need: dict[str, list[str]] = {"tags": [], "correspondents": [], "document_types": []}
    if trigger == "content":
        need["correspondents"].append(condition)
        return need
    need["tags"] += list(proposal.tags or [])
    if trigger != "keyword" and review_tag and review_tag not in need["tags"]:
        need["tags"].append(review_tag)
    if proposal.document_type:
        need["document_types"].append(proposal.document_type)
    if trigger == "correspondent":
        need["correspondents"].append(condition)
    elif trigger == "document_type":
        need["document_types"].append(condition)
    return {k: list(dict.fromkeys(v)) for k, v in need.items()}


def missing(proposal: RuleProposal, objects: dict, review_tag: str = "") -> dict[str, list[str]]:
    have = {e: {o["name"].lower() for o in objects.get(e, [])} for e in LABELS}
    return {e: [n for n in names if n.lower() not in have[e]] for e, names in required(proposal, review_tag).items()
            if any(n.lower() not in have[e] for n in names)}


def describe_missing(gaps: dict[str, list[str]]) -> str:
    return "; ".join(f"{LABELS[e]} {', '.join(f'„{n}“' for n in names)}" for e, names in gaps.items())


def create(session: Session, proposal: RuleProposal, client: PaperlessClient, review_tag: str = "",
           create_missing: bool = False) -> Result:
    if proposal.state != "approved":
        return Result(False, "Nur freigegebene Regeln lassen sich anlegen")
    existing = paperless_rules.load(client)
    if existing["errors"] and not any(existing["objects"].values()):
        return Result(False, "Paperless nicht lesbar: " + "; ".join(existing["errors"]))
    objects = existing["objects"]
    created: list[str] = []
    gaps = missing(proposal, objects, review_tag)
    if gaps and not create_missing:
        return Result(False, f"In Paperless fehlt noch: {describe_missing(gaps)} – mit „fehlende mit anlegen“ legt der "
                             "Companion sie an, oder lege sie in Paperless selbst an")
    try:
        for endpoint, names in gaps.items():
            for name in names:
                obj = client.write("POST", f"/api/{endpoint}/", {"name": name, "matching_algorithm": 0})
                objects.setdefault(endpoint, []).append(obj)
                created.append(f"{LABELS[endpoint]} „{name}“")
        by_name = {e: {o["name"].lower(): o for o in objects.get(e, [])} for e in LABELS}
        ids = {e: {n: o["id"] for n, o in objs.items()} for e, objs in by_name.items()}
        payload = rule_proposals.api_payload(proposal, ids, by_name, review_tag)
        changes = payload if isinstance(payload, list) else [payload]
        for change in changes:
            if "PATCH" in change:
                path = change["PATCH"]
                client.write("PATCH", path, {k: v for k, v in change.items() if k != "PATCH"})
            else:
                client.write("POST", "/api/workflows/", change)
    except PaperlessError as exc:
        done = f" (schon angelegt: {', '.join(created)})" if created else ""
        return Result(False, f"Anlegen in Paperless fehlgeschlagen: {exc}{done}", created)
    rule_proposals.set_state(proposal, "created", session)
    what = {"content": "Zuordnung am Korrespondenten gesetzt", "keyword": "Zuordnung an Tag/Typ gesetzt"}.get(
        proposal.trigger or "correspondent", "Workflow angelegt")
    extra = f" · neu angelegt: {', '.join(created)}" if created else ""
    return Result(True, f"In Paperless angelegt: {what} – „{rule_proposals.label(proposal)}“{extra}", created)
