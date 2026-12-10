"""Schlanker Client für die Paperless-NGX-REST-API."""

import re
from collections.abc import Iterator
from urllib.parse import unquote

import httpx

class PaperlessError(RuntimeError):
    pass


def explain(exc: Exception) -> str:
    """Fehlertext mit Hinweis auf die üblichen Ursachen (statt nur „400 Bad Request“)."""
    text = str(exc)
    response = getattr(exc, "response", None)
    if response is None:
        return text
    status = response.status_code
    body = re.sub(r"<[^>]+>", " ", response.text or "")
    body = " ".join(body.split())[:160]
    if status == 400 and (not body or "Bad Request (400)" in body):
        return (f"{text} – Paperless lehnt die Adresse ab, unter der der Companion es aufruft. Meist steht diese Adresse "
                "nicht in PAPERLESS_ALLOWED_HOSTS bzw. passt nicht zu PAPERLESS_URL in der Paperless-Konfiguration "
                "(z.B. nach einem Umzug auf eine andere IP oder nach dem Einrichten einer Domain). Abhilfe: die Adresse aus "
                "den Companion-Einstellungen dort eintragen oder im Companion die Adresse verwenden, die in PAPERLESS_URL steht.")
    if status == 401:
        return f"{text} – der API-Token ist ungültig oder abgelaufen (Einstellungen → Paperless)."
    if status == 403:
        return f"{text} – dem Paperless-Benutzer des Companion fehlt dafür eine Berechtigung."
    return f"{text}{f' – Antwort: {body}' if body else ''}"


class PaperlessClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            # Bewusst ohne feste API-Version: Paperless nutzt dann seine aktuelle Standardversion.
            # Eine fest angefragte, nicht mehr unterstützte Version beantwortet Paperless mit 406.
            headers={"Authorization": f"Token {token}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )
        self.server_version: str | None = None
        self.api_version: str | None = None

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, **params) -> dict:
        try:
            response = self._client.get(path, params=params)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"GET {path}: {explain(exc)}") from exc
        # Paperless meldet bei authentifizierten Anfragen Server- und API-Version
        self.server_version = response.headers.get("x-version", self.server_version)
        self.api_version = response.headers.get("x-api-version", self.api_version)
        return response.json()

    def _paginate(self, path: str, **params) -> Iterator[dict]:
        page = 1
        while True:
            data = self._get(path, page=page, **params)
            yield from data.get("results", [])
            if not data.get("next"):
                return
            page += 1

    def ping(self) -> dict:
        self._get("/api/documents/", page_size=1)
        return {"version": self.server_version, "api_version": self.api_version}

    def current_user(self) -> dict:
        """Angemeldeter API-Benutzer mit Rechten (aus /api/ui_settings/), leer wenn nicht lesbar."""
        try:
            data = self._get("/api/ui_settings/")
        except PaperlessError:
            return {}
        user = data.get("user") or {}
        return {"username": user.get("username") or user.get("display_name"), "is_superuser": bool(user.get("is_superuser")),
                "permissions": data.get("permissions") or []}

    def objects(self, endpoint: str) -> list[dict]:
        """Vollständige Einträge (z.B. Tags mit Zuordnungsregel „match“/„matching_algorithm“)."""
        return list(self._paginate(f"/api/{endpoint}/", page_size=500))

    def names(self, endpoint: str) -> dict[int, str]:
        return {item["id"]: item["name"] for item in self._paginate(f"/api/{endpoint}/", page_size=500)}

    def documents_modified_after(self, since_iso: str | None) -> Iterator[dict]:
        params = {"page_size": 50, "ordering": "modified"}
        if since_iso:
            params["modified__gt"] = since_iso
        yield from self._paginate("/api/documents/", **params)

    def get_document(self, doc_id: int) -> dict:
        return self._get(f"/api/documents/{doc_id}/")

    def search(self, query: str, start=None, end=None, limit: int = 10) -> list[dict]:
        """Volltextsuche (nur lesend), optional auf einen Zeitraum des Dokumentdatums begrenzt."""
        params = {"query": query, "page_size": limit, "fields": "id,title,correspondent,created"}
        if start:
            params["created__date__gte"] = start.isoformat()
        if end:
            params["created__date__lte"] = end.isoformat()
        return list(self._get("/api/documents/", **params).get("results", []))[:limit]

    def search_ids(self, query: str, limit: int = 3000) -> list[int]:
        """IDs aller Treffer der Volltextsuche (nur lesend) – z.B. für einen an einer Regel ergänzten Text."""
        ids = []
        for item in self._paginate("/api/documents/", query=query, fields="id", page_size=100):
            ids.append(item["id"])
            if len(ids) >= limit:
                break
        return ids

    def all_documents_metadata(self) -> tuple[int, Iterator[dict]]:
        """Alle Dokumente ohne Inhalt (für den Archiv-Index). Liefert (Anzahl, Iterator)."""
        params = {
            "page_size": 100,
            "ordering": "id",
            "truncate_content": "true",
            "fields": "id,title,correspondent,document_type,created,created_date,modified,tags,"
                      "page_count,original_file_name,custom_fields",
        }
        count = self._get("/api/documents/", page_size=1).get("count", 0)
        return count, self._paginate("/api/documents/", **params)

    def preview(self, doc_id: int, kind: str = "preview") -> tuple[bytes, str]:
        """Vorschau (PDF, kind="preview") oder Vorschaubild (kind="thumb"). Gibt (Inhalt, Content-Type) zurück."""
        try:
            response = self._client.get(f"/api/documents/{doc_id}/{kind}/", timeout=60)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Vorschau {doc_id}: {explain(exc)}") from exc
        return response.content, response.headers.get("content-type", "application/octet-stream")

    def download(self, doc_id: int, original: bool = False) -> tuple[bytes, str]:
        """Lädt die (archivierte) Datei. Gibt (Inhalt, Dateiname) zurück."""
        try:
            response = self._client.get(
                f"/api/documents/{doc_id}/download/", params={"original": "true"} if original else None, timeout=120
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Download {doc_id}: {explain(exc)}") from exc
        disposition = response.headers.get("content-disposition", "")
        match = re.search(r"filename\*=utf-8''([^;]+)", disposition, re.IGNORECASE) or re.search(
            r'filename="?([^";]+)"?', disposition
        )
        name = unquote(match.group(1)) if match else f"{doc_id}.pdf"
        return response.content, name

    def write(self, method: str, path: str, data: dict) -> dict:
        """POST/PATCH an die Paperless-API (nur für ausdrücklich ausgelöste Aktionen, z.B. „Regel anlegen“).
        Fehler mit der Antwort von Paperless, damit klar ist, welches Feld nicht passt."""
        try:
            response = self._client.request(method, path, json=data)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            body = " ".join((exc.response.text or "").split())[:400]
            raise PaperlessError(f"{method} {path}: {explain(exc)}" + (f" – {body}" if body and body not in explain(exc) else "")) from exc
        except httpx.HTTPError as exc:
            raise PaperlessError(f"{method} {path}: {explain(exc)}") from exc
        return response.json() if response.content else {}

    def ensure_tag(self, name: str) -> int:
        for item in self._paginate("/api/tags/", page_size=500, name__iexact=name):
            if item["name"].lower() == name.lower():
                return item["id"]
        try:
            response = self._client.post("/api/tags/", json={"name": name, "matching_algorithm": 0})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Tag {name!r} anlegen: {explain(exc)}") from exc
        return response.json()["id"]

    def add_tag(self, doc_ids: list[int], tag_name: str) -> None:
        tag_id = self.ensure_tag(tag_name)
        payload = {"documents": doc_ids, "method": "add_tag", "parameters": {"tag": tag_id}}
        try:
            self._client.post("/api/documents/bulk_edit/", json=payload).raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Tag setzen: {explain(exc)}") from exc

    def update_document(self, doc_id: int, data: dict) -> None:
        """Einzelne Metadaten setzen (title, correspondent, document_type, tags als IDs)."""
        try:
            self._client.patch(f"/api/documents/{doc_id}/", json=data).raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Dokument {doc_id} aktualisieren: {explain(exc)}") from exc

    def delete_document(self, doc_id: int) -> None:
        """Löscht ein Dokument (landet in Paperless im Papierkorb)."""
        try:
            self._client.delete(f"/api/documents/{doc_id}/").raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Löschen {doc_id}: {explain(exc)}") from exc

    # ------------------------------------------------------------------ Custom Fields

    def custom_field_definitions(self) -> list[dict]:
        return list(self._paginate("/api/custom_fields/", page_size=500))

    def create_custom_field(self, name: str, data_type: str) -> dict:
        try:
            response = self._client.post("/api/custom_fields/", json={"name": name, "data_type": data_type})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Custom Field {name!r} anlegen: {explain(exc)}") from exc
        return response.json()

    def set_custom_fields(self, doc_id: int, values: dict[int, object]) -> None:
        """Setzt Felder (Feld-ID -> bereits kodierter Wert, None = leeren).

        Andere Custom Fields des Dokuments bleiben unverändert erhalten.
        """
        doc = self.get_document(doc_id)
        merged = [cf for cf in doc.get("custom_fields", []) if cf["field"] not in values]
        merged += [{"field": field_id, "value": value} for field_id, value in values.items()]
        try:
            response = self._client.patch(f"/api/documents/{doc_id}/", json={"custom_fields": merged})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Dokument {doc_id} aktualisieren: {explain(exc)}") from exc
