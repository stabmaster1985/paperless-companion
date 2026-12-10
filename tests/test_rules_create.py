"""Freigegebene Regeln auf Knopfdruck in Paperless anlegen (nur wenn eingeschaltet)."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import session_scope
from app.main import create_app
from app.models import RuleProposal
from tests.conftest import PAPERLESS
from tests.test_pipeline import run_all


@pytest.fixture
def client(settings, mock_api):
    app = create_app(settings, start_worker=False)
    with TestClient(app) as c:
        run_all(session_scope, settings)
        yield c


def add_rule(key, trigger, condition, tags=(), document_type=None, terms=None, state="approved"):
    with session_scope() as s:
        p = RuleProposal(correspondent=key, trigger=trigger, condition=condition, tags=list(tags),
                         document_type=document_type, match_terms=terms, state=state, basis={})
        s.add(p)
        s.flush()
        return p.id


def state_of(pid):
    with session_scope() as s:
        return s.get(RuleProposal, pid).state


def test_disabled_by_default(client):
    pid = add_rule("Stadtwerke", "correspondent", "Stadtwerke", ["Haus"], "Rechnung")
    r = client.post(f"/rules/proposals/{pid}/create")
    assert "ausgeschaltet" in r.text and state_of(pid) == "approved"
    assert "In Paperless anlegen</button>" not in client.get("/rules").text


def test_create_workflow(client, settings, mock_api):
    settings.rules_create_enabled = True
    settings.rules_review_tag = "Steuer"
    settings.rules_write_token = "schreibrecht"
    sent, auth = [], []
    mock_api.post(f"{PAPERLESS}/api/workflows/").mock(
        side_effect=lambda req: (sent.append(json.loads(req.content)), auth.append(req.headers["Authorization"]),
                                 httpx.Response(201, json={"id": 7}))[2])
    pid = add_rule("Stadtwerke", "correspondent", "Stadtwerke", ["Haus"], "Rechnung")
    assert "In Paperless anlegen</button>" in client.get("/rules").text
    r = client.post(f"/rules/proposals/{pid}/create")
    assert "In Paperless angelegt: Workflow angelegt" in r.text and state_of(pid) == "created"
    wf = sent[0]
    assert wf["name"] == "Companion: Stadtwerke" and wf["triggers"] == [{"type": 2, "filter_has_correspondent": 10}]
    assert wf["actions"] == [{"type": 1, "assign_tags": [31, 30], "assign_document_type": 20}]  # Haus + Prüf-Tag Steuer
    assert auth == ["Token schreibrecht"]  # eigenes Token mit Schreibrecht


def test_missing_tag_reported_or_created(client, settings, mock_api):
    settings.rules_create_enabled = True
    created_tags, workflows = [], []
    mock_api.post(f"{PAPERLESS}/api/tags/").mock(
        side_effect=lambda req: (created_tags.append(json.loads(req.content)), httpx.Response(201, json={"id": 99, "name": "Strom"}))[1])
    mock_api.post(f"{PAPERLESS}/api/workflows/").mock(
        side_effect=lambda req: (workflows.append(json.loads(req.content)), httpx.Response(201, json={"id": 8}))[1])
    pid = add_rule("Mobilfunk AG", "correspondent", "Mobilfunk AG", ["Strom", "Haus"])
    assert "fehlende mit anlegen" in client.get("/rules").text
    r = client.post(f"/rules/proposals/{pid}/create")
    assert "In Paperless fehlt noch: Tag „Strom“" in r.text and state_of(pid) == "approved" and not workflows
    r = client.post(f"/rules/proposals/{pid}/create", data={"create_missing": "1"})
    assert "neu angelegt: Tag „Strom“" in r.text and state_of(pid) == "created"
    assert created_tags == [{"name": "Strom", "matching_algorithm": 0}]
    assert workflows[0]["actions"][0]["assign_tags"] == [99, 31]


def test_content_rule_sets_matching_and_errors_are_shown(client, settings, mock_api):
    settings.rules_create_enabled = True
    patched = []
    route = mock_api.patch(f"{PAPERLESS}/api/correspondents/10/").mock(
        return_value=httpx.Response(400, json={"match": ["Ungültiger regulärer Ausdruck"]}))
    pid = add_rule("text:Stadtwerke", "content", "Stadtwerke", terms=["iban:DE89370400440532013000"])
    r = client.post(f"/rules/proposals/{pid}/create")
    assert "Anlegen in Paperless fehlgeschlagen" in r.text and "Ungültiger regulärer Ausdruck" in r.text
    assert state_of(pid) == "approved"
    route.mock(side_effect=lambda req: (patched.append(json.loads(req.content)), httpx.Response(200, json={"id": 10}))[1])
    r = client.post(f"/rules/proposals/{pid}/create")
    assert "Zuordnung am Korrespondenten gesetzt" in r.text and state_of(pid) == "created"
    assert patched[0]["matching_algorithm"] == 4 and patched[0]["is_insensitive"] is True and "DE89" in patched[0]["match"]
    # nur freigegebene
    other = add_rule("Mobilfunk AG", "correspondent", "Mobilfunk AG", ["Haus"], state="proposed")
    assert "Nur freigegebene" in client.post(f"/rules/proposals/{other}/create").text
