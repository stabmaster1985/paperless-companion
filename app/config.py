from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Paperless
    paperless_url: str = "http://paperless:8000"
    paperless_public_url: str = ""  # URL für Links im Browser, falls abweichend
    paperless_token: str = ""

    # App
    data_dir: Path = Path("/data")
    app_password: str = ""
    secret_key: str = "bitte-aendern"
    webhook_token: str = ""
    ics_token: str = ""
    api_token: str = ""  # Schnittstelle /api/faellig (z.B. für das Firefly Dashboard); leer = abgeschaltet
    timezone: str = "Europe/Berlin"

    # Synchronisation
    sync_interval_minutes: int = 15
    initial_sync_days: int = 90

    # Zuordnung Paperless-Dokumenttyp -> Art (kommagetrennt, Groß/Klein egal)
    doctypes_invoice: str = "Rechnung,Quittung"
    doctypes_contract: str = "Vertrag,Versicherung,Police"
    doctypes_warranty: str = "Kaufbeleg,Kassenbon,Garantie"
    doctypes_reimbursement: str = "Leistungsabrechnung,Erstattung,Beihilfebescheid"
    doctypes_notice: str = "Bescheid,Steuerbescheid"
    doctypes_other: str = ""  # nie auswerten (z.B. Gehaltsabrechnung, Kontoauszug)
    # Rechnungen mit diesem Tag gelten als erstattungsfähig (z.B. Arztrechnungen): ohne verknüpfte Erstattung „noch offen“
    reimbursable_tag: str = ""

    # Home Assistant per MQTT (Discovery) – optional, standardmäßig aus
    mqtt_enabled: bool = False
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_password: str = ""
    mqtt_base_topic: str = "paperless_companion"
    mqtt_discovery_prefix: str = "homeassistant"
    mqtt_publish_interval: int = 900  # Sekunden zwischen regelmäßigen Veröffentlichungen
    public_url: str = ""  # Adresse des Companion im Heimnetz, für Links in Home Assistant
    keyword_classification: bool = True

    # LLM
    llm_provider: Literal["none", "ollama"] = "ollama"
    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_keep_alive: str = "2m"
    ollama_num_ctx: int = 4096
    ollama_timeout_seconds: int = 900
    llm_max_chars: int = 6000
    llm_auto_accept: bool = False
    # Zeitfenster für die AI, z.B. "22-6" (nachts) – leer = immer. Außerhalb läuft nur die Regel-Erkennung,
    # die AI-Abfrage wird im nächsten Zeitfenster nachgeholt.
    llm_active_hours: str = ""
    # CPU-Threads für Ollama (0 = Ollama entscheidet). Weniger Threads = langsamer, aber schonender.
    ollama_num_thread: int = 0

    # Übernahme nach Paperless (nur nach Zustimmung auf der Seite „Für Paperless“):
    # fehlende Felder (Betrag, Fällig am …) dabei anlegen
    writeback_create_fields: bool = True

    # Namen der Paperless-Custom-Fields je Rolle (leer = nicht verwenden)
    field_amount: str = "Betrag"
    field_due_date: str = "Fällig am"
    field_paid_on: str = "Bezahlt am"
    field_cancel_by: str = "Kündigung bis"
    field_term_end: str = "Vertragsende"
    field_warranty_end: str = "Garantie bis"
    field_comment: str = "Kommentar"
    field_related: str = "gehört zu"
    field_summary: str = "Zusammenfassung KI"
    # Verträge in Paperless (optional, leer = aus): Monatsbeitrag, Vertragsbeginn, Laufzeit und Kündigungsfrist als Text
    field_monthly_cost: str = ""
    field_contract_start: str = ""
    field_contract_terms: str = ""
    # Rechnungen aus „Fällig am“ ohne „Bezahlt am“, die länger als N Tage fällig sind, gelten als erledigt
    fields_open_max_age_days: int = 90
    # Vorgänge schlagen die Verknüpfung im Feld „gehört zu“ vor
    cases_propose_links: bool = True

    # KI-Zusammenfassung: manual (nur per Knopf) | new (neue Dokumente automatisch) | off
    summary_mode: Literal["off", "manual", "new"] = "manual"
    # Metadaten-Vorschläge (Titel, Tags, Korrespondent, Dokumenttyp): off | manual | new (= für jedes neu analysierte Dokument)
    meta_mode: Literal["off", "manual", "new"] = "new"
    meta_max_input_chars: int = 2500
    # Jahres-Tags (z.B. „2026“): nie vorschlagen oder nur passend zum Dokumentdatum – nie, weil die Zahl im Text steht
    year_tags: Literal["off", "date"] = "date"
    # Serien wiederkehrender Dokumente: Werte einheitlicher Serien selbst vormerken (du überträgst weiterhin selbst)
    series_auto_accept: bool = False
    summary_max_input_chars: int = 3500

    # Steuer-Export: Tags (auch „Steuer: Kategorie“) und Dokumenttypen, die steuerrelevant sind
    tax_tags: str = "Steuer"
    tax_doctypes: str = ""

    # Zahlungsabgleich mit Firefly III
    firefly_url: str = ""
    firefly_token: str = ""
    # Optional: Adresse deines Firefly-Dashboards (firefly-dashboard), für Links zur Kontrolle von Buchungen
    firefly_dashboard_url: str = ""
    firefly_lookback_days: int = 120
    recurring_lookback_days: int = 1830  # regelmäßige Zahlungen: Abbuchungen der letzten 5 Jahre auswerten
    # Sicherungen der Companion-Datenbank: Ordner (leer = <DATA_DIR>/backups), Anzahl, Uhrzeit (0–23, leer = aus)
    backup_dir: str = ""
    backup_keep: int = 14
    backup_hour: int | None = 3
    firefly_auto_accept: bool = False
    # Buchungen ohne Beleg: Abbuchungen ab diesem Betrag der letzten … Tage prüfen
    receipts_min_amount: float = 50.0
    receipts_lookback_days: int = 90
    # Regeln: Textmerkmale (IBAN, Domain …) im Hintergrund aus dem Archiv lesen; Tag, den vorgeschlagene Regeln zusätzlich setzen
    text_scan_enabled: bool = True
    rules_review_tag: str = ""  # eindeutige Treffer (Betrag + Rechnungsnr./IBAN) direkt als bezahlt markieren
    # Freigegebene Regeln auf Knopfdruck in Paperless anlegen (Standard aus); eigenes Token mit Schreibrecht für
    # Workflows/Tags/Korrespondenten/Typen – leer = das normale Paperless-Token
    rules_create_enabled: bool = False
    rules_write_token: str = ""

    # Aufbewahrung
    retention_tag: str = "Löschkandidat"
    retention_delete_enabled: bool = False

    # Update-Prüfung und Update-Knopf (wie im firefly-dashboard)
    update_check: bool = True
    update_repo: str = "stabmaster1985/paperless-companion"
    update_github_token: str = ""  # nötig, solange das Repository privat ist (nur Lesezugriff)
    update_webhook_url: str = ""  # n8n-Workflow n8n/paperless-companion-update.json
    update_webhook_header: str = "X-Update-Key"
    update_webhook_secret: str = ""

    # Erinnerungen
    reminder_days: str = "30,7,1"
    # Übersicht: Zeitraum der Liste „Nächste … Tage“ und ob regelmäßige Vertragszahlungen dort mit erscheinen
    overview_days: int = 60
    overview_contract_payments: bool = False
    reminder_hour: int = 8
    ntfy_url: str = ""
    ntfy_token: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = ""
    smtp_starttls: bool = True

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'companion.db'}"

    @property
    def paperless_link_base(self) -> str:
        return (self.paperless_public_url or self.paperless_url).rstrip("/")

    @property
    def reminder_day_list(self) -> list[int]:
        return sorted({int(d) for d in _split(self.reminder_days)}, reverse=True)

    @property
    def firefly_enabled(self) -> bool:
        return bool(self.firefly_url and self.firefly_token)

    @property
    def tax_tag_list(self) -> list[str]:
        return [t.lower() for t in _split(self.tax_tags)]

    @property
    def tax_doctype_list(self) -> list[str]:
        return [t.lower() for t in _split(self.tax_doctypes)]

    def doctype_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for kind, raw in (
            ("invoice", self.doctypes_invoice),
            ("contract", self.doctypes_contract),
            ("notice", self.doctypes_notice),
            ("warranty", self.doctypes_warranty),
            ("reimbursement", self.doctypes_reimbursement),
            ("other", self.doctypes_other),
        ):
            for name in _split(raw):
                mapping[name.lower()] = kind
        return mapping

    def llm_allowed_at(self, hour: int) -> bool:
        """Liegt die Stunde im AI-Zeitfenster (LLM_ACTIVE_HOURS)?"""
        spec = self.llm_active_hours.strip()
        if not spec:
            return True
        try:
            start, end = (int(part) % 24 for part in spec.split("-", 1))
        except ValueError:
            return True
        if start == end:
            return True
        return start <= hour < end if start < end else hour >= start or hour < end

    @property
    def llm_enabled(self) -> bool:
        return self.llm_provider == "ollama" and bool(self.ollama_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()
