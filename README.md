# Paperless Companion

[![Tests](https://github.com/stabmaster1985/paperless-companion/actions/workflows/tests.yml/badge.svg)](https://github.com/stabmaster1985/paperless-companion/actions/workflows/tests.yml)
[![Unterstützen mit PayPal](https://img.shields.io/badge/Unterst%C3%BCtzen-PayPal-00457C?logo=paypal&logoColor=white)](https://www.paypal.me/FrankTylinski)

Fristen-, Rechnungs- und Vertragscockpit für [Paperless NGX](https://docs.paperless-ngx.com/).

Paperless archiviert Dokumente und macht sie durchsuchbar. Der Companion leitet daraus ab,
**was zu tun ist**:

- **Verträge:** Laufzeit, Verlängerung und Kündigungsfrist werden erkannt. Der Companion
  berechnet den letzten Kündigungstag und erinnert rechtzeitig.
- **Rechnungen:** Betrag, Fälligkeit, IBAN und Lastschrift werden erkannt. Status offen,
  bezahlt oder überfällig.
- **Garantie und Gewährleistung:** Ablaufdatum je Kauf.
- **Erstattungen:** Leistungsabrechnungen (Krankenversicherung, Beihilfe …) mit den in Paperless verknüpften
  Rechnungen – Summe, Erstattung, Eigenanteil (für die Steuer) und Geldeingang aus Firefly.
- **Zahlungsabgleich mit Firefly III:** Abbuchungen werden offenen Rechnungen zugeordnet
  (Betrag, Rechnungsnummer im Verwendungszweck, IBAN, Empfänger).
- **Vorgänge:** Dokumente und Notizen zu einem Fall bündeln (z.B. Schadensfall, Widerspruch),
  mit Zeitstrahl und Wiedervorlage.
- **Steuer-Export:** alle Belege eines Jahres als ZIP mit Ordnern je Kategorie und
  CSV-Übersicht.
- **Aufbewahrungsfristen:** Regeln je Dokumenttyp oder Tag, Löschvorschläge für das gesamte
  Archiv mit Protokoll.
- **Dashboard:** anstehende Fristen, offene Beträge, monatliche Fixkosten.
- **Erinnerungen** per ntfy oder E-Mail sowie ein **Kalender-Feed (ICS)** für Handy und Outlook.
- **Serien:** Wiederkehrende Dokumente (Lohnabrechnungen, Kontoauszüge, Abschläge) werden erkannt; Titel nach Muster,
  Tags und Typ kommen aus den schon abgelegten Dokumenten der Serie – ohne AI, als Block vormerkbar, mit Regel-Vorlage
  für Paperless.
- **Home Assistant:** Kennzahlen per MQTT-Discovery (offene Rechnungen, Fristen, Erstattungen …), optional.
- **Paperless bleibt unangetastet:** Vorschläge für deine Custom Fields übernimmst du gezielt
  auf der Seite „Für Paperless“.

Alles läuft lokal. Die Dokumente verlassen dein Netzwerk nicht.

## Screenshots

Alle Daten in den Bildern sind frei erfunden. Neu erzeugen mit `python scripts/screenshots.py` (siehe Skript).

**Übersicht** – was zu tun ist: zu prüfende Dokumente, offene Vorschläge, Fristen, offene Beträge. Die Liste
„Nächste … Tage“ zeigt Kündigungsfristen, Vertragsenden, fällige Rechnungen, Garantien, Wiedervorlagen sowie Nach- und
Vorauszahlungen aus Bescheiden. Zeitraum (Standard 60 Tage) und ob auch die regelmäßigen Zahlungen von Verträgen und
Abos erscheinen, stellst du unter Einstellungen → Übersicht ein (`OVERVIEW_DAYS`, `OVERVIEW_CONTRACT_PAYMENTS`).

![Übersicht](docs/screenshots/dashboard.png)

**Dokument prüfen** – das Dokument links (in Fensterbreite, vergrößerbar, mit „Groß“ bildschirmfüllend,
am Handy zuklappbar), die erkannten Felder rechts. Kleine Marken zeigen die Herkunft jedes Werts (Regel, AI,
Paperless, Firefly, gelernt). Passt eine Firefly-Buchung, steht sie oben; passt sie nicht, lässt sich die
Zuordnung lösen oder direkt in Firefly nach der richtigen Buchung suchen.

![Dokument prüfen](docs/screenshots/dokument.png)

**Für Paperless** – Vorschläge für Titel, Tags, Korrespondent und Dokumenttyp werden erst im Companion
vorgemerkt und später gesammelt übertragen. Ähnliche Dokumente lassen sich gleich mit vormerken.

![Für Paperless](docs/screenshots/fuer-paperless.png)

**Serien** – wiederkehrende Dokumente mit Titelmuster, üblichen Tags und Typ aus den schon abgelegten Dokumenten;
in „Für Paperless“ lässt sich eine ganze Serie auf einmal vormerken.

![Serien](docs/screenshots/serien.png)

**Regeln** – aus deinen Daten abgeleitete Vorschläge für Paperless-Regeln, z.B. den Korrespondenten an
IBAN, Domain oder Kundennummer erkennen. Mit Auswirkung auf dein Archiv, bevor du etwas anlegst.

![Regeln](docs/screenshots/regeln.png)

**Dokumente zur Regel** – welche Dokumente eine Regel trifft, mit Vorschau zum Nachprüfen.

![Dokumente zur Regel](docs/screenshots/regel-dokumente.png)

Bei jedem Dokument stehen die passenden Aktionen direkt in der Zeile: „✓ passt so – ausblenden“ (nur im Companion,
unter „Ausgeblendet“ wieder einblenden; für angehakte Dokumente auch gesammelt in der Leiste „Angehakte“), bei Text-Regeln je Merkmal „aus Regel entfernen“ bzw. „gehört mir“ und
„anderer Korrespondent“ zum Vormerken. Bei Text-Regeln stehen oben die Merkmale (eines genügt – oder-verknüpft) mit
„✕“ zum Entfernen und **„Merkmal ergänzen“**: ein Text (Firmenname, Vertragsnummer …), eine IBAN, USt-IdNr. oder
Domain. Die App sucht es per Paperless-Volltextsuche in allen Dokumenten (nur lesend), prüft neue Dokumente beim
Einlesen und nimmt es in das Muster für Paperless auf.

![Aktionen an Dokumenten einer Regel](docs/screenshots/regel-dokument-aktionen.png)

**Mögliche Fehlzuordnungen** – alle Regeln „Korrespondent aus Text“ auf einer Seite: Dokumente, deren Merkmale zu einem
anderen Absender passen oder die noch keinen haben, mit „steht jetzt bei“, „passt zu“ und „wegen“. Filter nach Art,
jetzigem und passendem Absender sowie Tag (z.B. „Inbox“); angehakte gesammelt vormerken oder „passt so“ ausblenden.

![Mögliche Fehlzuordnungen](docs/screenshots/fehlzuordnungen.png)

**Probe: Regeln auf vorhandene Dokumente** – Paperless wendet Zuordnungen und Workflows nur auf neu eingehende Dokumente an;
vorhandene ändern sich durch Freigeben oder Anlegen nicht. Die Probe (Menü *Archiv → Regel-Probe* oder Knopf oben auf der
Regelseite) rechnet trotzdem aus,
wie jedes vorhandene Dokument mit allen angelegten und freigegebenen Regeln zusammen eingestuft würde, käme es heute neu:
erst „Korrespondent aus Text“, dann mit diesem Korrespondenten die Regeln für Tags/Typ. Ergebnis in vier Gruppen:
**mehrdeutig** (mehrere Regeln wollen verschiedene Korrespondenten/Typen – Paperless nähme irgendeinen), **weicht ab**,
**würde ergänzen**, **passt** und **nicht erkannt** (keine Regel greift – das heißt nicht „richtig“, sondern das Dokument bliebe, wie es ist; der Grund steht dabei: ohne bekanntes Merkmal, Regel des Absenders erkennt es nicht, keine Regel für diesen Absender oder noch nicht gelesen). Wahlweise nur mit den schon angelegten Regeln oder auch mit den offenen Vorschlägen (zum Ausprobieren vor dem Freigeben). Mit dem Filter
**„Nur Dokumente mit Tag“** (Knopf „Nur Inbox“) siehst du, wie gut die Regeln die noch nicht einsortierten Dokumente
einordnen würden („… % eindeutig erledigt“); angehakte Ergänzungen lassen sich gleich vormerken (übertragen wie immer
erst unter „Für Paperless“, mehrdeutige nie). Zuordnungen in Paperless, die nicht aus
diesen Regeln stammen (z.B. „automatisch“), werden aufgelistet, weil sie beim Eingang mitkonkurrieren. Nur lesend.

![Probe: Regeln auf vorhandene Dokumente](docs/screenshots/regel-probe.png)

**Rechnungen** – offen, bezahlt, überfällig; passende Abbuchungen aus Firefly III werden vorgeschlagen. Filter nach
Absender und Datum (Rechnungsdatum, sonst Fälligkeit); angehakte Rechnungen lassen sich gesammelt als bezahlt markieren
(am Fälligkeitstag, heute oder an einem Datum) oder wieder öffnen – praktisch, um alte Rechnungen schnell abzuhaken.
Bei Rechnungen mit Dokument wird der Status für Paperless nur vorgemerkt.

![Rechnungen](docs/screenshots/rechnungen.png)

**Rechnung ohne Dokument** – für Zahlungen ohne Beleg in Paperless (Handwerker bar abgesprochen, private Rückzahlung,
Rechnung kommt erst noch): unter Rechnungen „+ Rechnung ohne Dokument“ mit Empfänger, Betrag, Fälligkeit, Zahlungsart,
optional IBAN, Rechnungsnummer und Notiz. Sie verhält sich wie jede andere Rechnung – Liste, Übersicht, Erinnerungen,
Kalender, Zahlungsabgleich mit Firefly (auch Teilzahlungen; Buchung auf der Detailseite selbst suchen), von Hand
„bezahlt“, Rückerstattung (vorgeschlagen aus Firefly-Geldeingängen oder von Hand eingetragen), Mahnungen
zuordnen (in der Auswahl unter „Mahnungen“ als „ohne Dokument“ markiert) und „bezahlt“ aus Home Assistant –
steht aber nur im Companion, nichts geht nach Paperless. In der Liste filtert „ohne Dokument“ bzw.
„mit Dokument“ zusätzlich zu den Reitern Offen/Bezahlt/Alle.

![Rechnung ohne Dokument](docs/screenshots/rechnung-ohne-dokument.png)

**Erstattungen** – Leistungsabrechnungen mit erwartetem Geld, gefundenem Geldeingang aus Firefly und dem Eigenanteil.
Welche Rechnungen dazugehören, kommt aus den Paperless-Verknüpfungen („gehört zu“) – nichts wird doppelt gepflegt.

![Erstattungen](docs/screenshots/erstattungen.png)

![Erstattung mit verknüpften Rechnungen](docs/screenshots/erstattung.png)

**Sammelaufgaben** – alles, was der Companion selbst zuordnen kann, auf einer Seite: Zahlungen zu Rechnungen,
Belege zu Buchungen, vollständige Inbox-Dokumente und Kündigungsbestätigungen. Sichere Fälle sind vorausgewählt –
prüfen und mit einem Klick übernehmen.

![Sammelaufgaben](docs/screenshots/sammelaufgaben.png)

**Nur im Companion** – was bei einer Neuinstallation ohne Datenordner verloren ginge (noch nicht nach Paperless
übertragen bzw. nur im Companion gespeichert) und was von selbst wiederkommt; dazu die Sicherung zum Herunterladen.

![Nur im Companion](docs/screenshots/nur-im-companion.png)

**Verträge** – Kündigungsfristen und Fixkosten (Zahlung mit Intervall, z.B. 480 € jährlich = 40 €/Monat; zuschaltbare
Rücklagen-Ansicht: was monatlich zurückzulegen ist und heute angespart sein sollte); Kündigungsbestätigungen werden dem Vertrag zugeordnet. Abos ohne
Dokument (z.B. Streaming) lassen sich direkt im Companion anlegen – aus den erkannten Abbuchungen mit einem Klick.

![Verträge](docs/screenshots/vertraege.png)

**Regelmäßige Zahlungen** – aus den Firefly-Abbuchungen erkannt: Abos und Verträge, die noch nicht erfasst sind,
Beitrags- oder Preiserhöhungen (Monatsbeitrag mit einem Klick übernehmen) und ausgebliebene Abbuchungen.

![Regelmäßige Zahlungen](docs/screenshots/regelmaessig.png)

**Rechnungen zu einer regelmäßigen Zahlung** – bei jeder Serie unter „Abbuchungen ansehen → Rechnungen zuordnen“: Zu jeder
Abbuchung sucht der Companion die passende Rechnung (gleicher Absender und Betrag, zeitlich passend) und schlägt alle
gesammelt vor – zugeordnet wird erst, wenn du bestätigst (auch Vorschläge des Zahlungsabgleichs). Über „Rechnungen suchen
und mehrere zuordnen“ verteilt der Companion gesuchte Rechnungen auf die freien Buchungen; anhaken und gesammelt bestätigen.
Die zugeordneten Rechnungen stehen danach direkt in den Abbuchungslisten (Abo, Vertrag, Regelmäßige Zahlungen), und die
Rechnung selbst zeigt, zu welchem Abo bzw. Vertrag und welcher Abbuchung sie gehört.
Für ein Abo mit monatlichen Rechnungen braucht es so keinen Vertrag.

![Rechnungen zu einer regelmäßigen Zahlung](docs/screenshots/rechnungen-zur-serie.png)

![Rechnung: gehört zum Abo](docs/screenshots/rechnung-zum-abo.png)

**Buchungen zuordnen** – am Vertrag bzw. Abo „Weitere Buchungen suchen und zuordnen“: Firefly nach Text und Betrag
durchsuchen – auch nach den Firefly-Merkmalen Kategorie, Tag, Firefly-Abo (Bill) und Budget (vorgeschlagen werden
Buchungen an den Empfänger des Vertrags), anhaken, zuordnen – auch wenn sie über einen anderen Empfänger laufen (z.B. einen
Bezahldienst). Mit „diese Suche merken“ kommen neue passende Buchungen beim Firefly-Abgleich automatisch zum Vertrag.
Die Suche nutzt die Abbuchungen, die der Firefly-Abgleich ohnehin lädt (sonst lädt sie einmal selbst); sie bleiben einen
Tag gemerkt – auch über Updates und Neustarts (Datei `firefly_cache.json` im Datenordner). „neu aus Firefly laden“ holt
sie sofort neu.

![Buchungen zuordnen](docs/screenshots/buchungen-zuordnen.png)

**Buchungen suchen** – unter „Regelmäßige Zahlungen → Buchungen suchen“ (oder bei den Verträgen „aus Buchungen anlegen“):
Firefly frei durchsuchen, passende Buchungen anhaken und daraus ein neues Abo anlegen (Monatsbeitrag und Rhythmus aus den
Buchungen) oder sie einem vorhandenen Vertrag zuordnen.

![Buchungen suchen](docs/screenshots/buchungen-suchen.png)

**Abo ohne Dokument** – das Vertragsdokument per Suche (Titel, Absender oder Paperless-ID) oder aus den Vorschlägen
anhängen; aus dem Abo wird dann ein normaler Vertrag. Einzelne Rechnungen zu den Abbuchungen ordnest du über
„Rechnungen zuordnen“ zu – dort auch je Buchung von Hand gesucht.

![Abo: Dokument anhängen](docs/screenshots/abo-dokument.png)

**Bescheide** – eigene Art für Steuer-, Grundsteuer-, Gebühren- oder Beitragsbescheide: Nachzahlung bzw. Erstattung
(mit Fälligkeit) und festgesetzte Vorauszahlungen werden erkannt. Die Vorauszahlungen sind eine **Zahlungspflicht**
bei den Verträgen – wie ein Abo mit erkannten Abbuchungen, aber ohne Kündigung; alle Bescheide hängen daran, der neueste
bestimmt Betrag und Rhythmus, die nächsten Termine erscheinen in Übersicht und Kalender. Ein bestehendes Abo lässt sich
unter „Art“ auf „Bescheid“ umstellen; ein Dokument (bisher Rechnung, Vertrag oder Sonstiges) wird mit „als Bescheid
zuordnen“ zum Bescheid – zugeordnete Buchungen, Abbuchungen und gemerkte Suchen bleiben dabei erhalten.

![Bescheide einer Zahlungspflicht](docs/screenshots/bescheide.png)

![Bescheid prüfen](docs/screenshots/bescheid-dokument.png)

**Verlauf** – was du zuletzt bearbeitet hast, wo das Dokument jetzt steht (z.B. bezahlt, wartet auf Übertragung)
und auf welcher Seite du danach gelandet bist; je Dokument auch auf der Dokumentseite.

![Verlauf](docs/screenshots/verlauf.png)

**Belege** – Abbuchungen aus Firefly III ohne Dokument in Paperless. Oben stehen die mit gefundenem Vorschlag
(ein Klick genügt), darunter die, zu denen noch ein Beleg fehlt. Jede Buchung zeigt die Angaben aus Firefly, die beim
Zuordnen helfen – Kategorie, Tags, Firefly-Abo, Budget, das Konto, von dem abgebucht wurde, die IBAN des Empfängers und
die Notiz; der Filter findet Buchungen auch darüber, und „Anzeigen“ blendet Notizen bzw. Firefly-Angaben ein oder aus.
Auswahllisten filtern nach Kategorie, Tag, Konto, Firefly-Abo oder Budget; offene Buchungen lassen sich anhaken (auch
„alle sichtbaren“) und gesammelt als „kein Beleg nötig“ markieren oder ihre Empfänger ausblenden.
Aktionen wie „kein Beleg nötig“ oder „Das ist der Beleg“ laufen ohne Neuladen – die Liste bleibt an ihrer Stelle. Buchungen, die zu einem Vertrag, Abo oder einer
Zahlungspflicht (Bescheid) gehören, gelten als „über Vertrag/Abo“ belegt – nicht als „kein Beleg nötig“; eine konkrete
Rechnung kann ihnen trotzdem noch zugeordnet werden.

![Belege](docs/screenshots/belege.png)

**Inbox** – Dokumente, bei denen die Erkennung nicht sicher genug war.

![Inbox](docs/screenshots/inbox.png)

**Am Handy** – Übersicht und Vorschläge einzeln durchgehen.

<p>
  <img src="docs/screenshots/handy-dashboard.png" alt="Übersicht am Handy" width="280">
  &nbsp;
  <img src="docs/screenshots/handy-review.png" alt="Vorschläge am Handy durchgehen" width="280">
</p>

## Wie die Erkennung funktioniert

```
Paperless ──Webhook / Abgleich alle 15 min──▶ Companion
                                               1. Art bestimmen (Dokumenttyp oder Schlüsselwörter)
                                               2. Regeln (Regex für deutsche Dokumente)
                                               3. Nur für fehlende Felder: lokales LLM (Ollama, optional)
                                               4. Sicher erkannt → automatisch übernommen
                                                  unsicher       → Inbox zur Bestätigung
```

- **Regeln** erkennen u.a. Gesamtbetrag, Rechnungsnummer und -datum, „zahlbar bis“ oder
  „innerhalb von 14 Tagen“, IBAN (mit Prüfsumme), Lastschrift, „bereits bezahlt“,
  Mindestlaufzeit, „verlängert sich um 12 Monate“, „Kündigungsfrist von 3 Monaten zum
  Monatsende“, Vertragsbeginn, monatliche oder jährliche Kosten und Garantiedauer.
- Das **LLM** wird nur für Felder gefragt, die die Regeln nicht sicher gefunden haben, und
  bekommt nur die relevanten Textstellen. Antworten werden geprüft: Beträge, Daten und
  Nummern, die nicht im Dokument stehen, werden verworfen.
- **Verträge** und **Bescheide** müssen immer bestätigt werden. Rechnungen und Garantien mit eindeutigen
  Angaben werden automatisch übernommen.
- Jedes Feld zeigt dauerhaft seine **Herkunft**: *Regel* (aus dem Text), *AI*, *Paperless* (deine
  Felder), *Firefly* (Bankbuchung), *Standard* oder *manuell* (von dir eingegeben oder geändert).
  ✓ heißt, dass du einen erkannten Wert unverändert bestätigt hast. Die Herkunft bleibt auch nach
  dem Bestätigen erhalten. In der Rechnungsliste steht z.B. „bezahlt 10.10. · Firefly ✓“.

## Installation (Docker)

Voraussetzung: Docker auf einem Host im selben Netz wie Paperless. Das kann ein LXC oder
eine VM unter Proxmox sein, gern derselbe Host wie Paperless. Der Companion braucht etwa
150–300 MB RAM.

```bash
cd ~
git clone https://github.com/stabmaster1985/paperless-companion.git
cd paperless-companion
cp .env.example .env
nano .env          # mindestens PAPERLESS_URL, PAPERLESS_TOKEN, APP_PASSWORD, SECRET_KEY
docker compose up -d --build
```

Danach ist die Oberfläche unter `http://<host>:8010` erreichbar.

**Paperless-Token:** In Paperless oben rechts *Profil → API-Auth-Token* erzeugen. Zum reinen
Lesen genügen Leserechte. Schreibrechte braucht der Benutzer erst, wenn du Vorschläge unter
„Für Paperless“ übernimmst oder Aufbewahrungsaktionen ausführst. Wer ganz sicher gehen will,
gibt dem Companion einen Benutzer mit reinen Leserechten.

**Ollama im Netzwerk nutzen:** Läuft Ollama im selben Docker (`COMPOSE_PROFILES=ollama`), ist
es standardmäßig nur vom Docker-Host erreichbar. Mit `OLLAMA_PUBLISH=11434` in der `.env` und
`docker compose up -d` ist es im ganzen Netzwerk unter `http://<host>:11434` erreichbar,
z.B. für n8n oder Open WebUI. Ollama hat keine Anmeldung, deshalb nur im Heimnetz verwenden
und den Port nie im Router freigeben.

**Lokale AI (optional):** siehe [docs/ollama-lxc.md](docs/ollama-lxc.md). Ohne Ollama
`LLM_PROVIDER=none` setzen. Dann arbeitet der Companion nur mit Regeln und der Inbox.

### Aktualisieren per n8n

Das läuft wie beim firefly-dashboard. `n8n/paperless-companion-update.json` ist ein fertiger
n8n-Workflow, der den Companion auf dem Docker-Host per SSH aktualisiert:

1. Das Repository unter `~/paperless-companion` holen: beim ersten Lauf klonen, danach
   `git pull --rebase --autostash`.
2. Neu bauen und starten (`docker compose up -d --build`).
3. Alte Images aufräumen und prüfen, ob der Container läuft.

Die `.env` und der Datenordner `data/` sind nicht im Repository und bleiben bei jedem Update
erhalten.

1. In n8n **Import from File** → `n8n/paperless-companion-update.json` wählen.
2. Im Knoten **Update auf Companion-Host** SSH-Zugangsdaten anlegen: Host ist die IP des
   LXC/der VM mit Docker, dazu Benutzer und privater Schlüssel. Der Benutzer braucht
   Docker-Rechte (root oder Gruppe `docker`) sowie `git` auf dem Host.
3. Im Knoten **Webhook** Header-Auth-Zugangsdaten anlegen (Name `X-Update-Key`, langer
   Zufallswert) und den Workflow aktivieren.
4. In der `.env` des Companion `UPDATE_WEBHOOK_URL` (Production URL des Webhooks) und
   `UPDATE_WEBHOOK_SECRET` (der Zufallswert) eintragen.

**Update-Knopf:** Unter **System** zeigt die Karte **Companion-Version** den laufenden Commit.
Sobald es auf GitHub Neues gibt, erscheinen dort die neuen Commits und der Knopf **Jetzt
aktualisieren**, und im Menü steht bei „System“ ein Hinweis „Update“. Nach dem Klick ruft der
Companion den n8n-Webhook auf (mit `typ`, `von`, `auf`). Die Seite lädt nach dem Neustart von
selbst neu. Die Prüfung fragt höchstens einmal pro Stunde bei GitHub nach. `UPDATE_CHECK=false`
schaltet sie ab, `UPDATE_REPO` wählt ein anderes Repository. Die Version schreibt der
Docker-Build aus dem `.git`-Verzeichnis in die Datei `version.json`.

Alternativ startest du den Workflow per **Test workflow** oder, wenn aktiviert, täglich um
4 Uhr. Der Webhook antwortet sofort mit 202, weil sich der Companion beim Neustart beendet.
Das Ergebnis steht in den n8n-Ausführungen. Ein Fehler bricht den Workflow mit der Ausgabe ab.

**Solange das Repository privat ist:**
- Für die Update-Prüfung braucht der Companion ein Token (`UPDATE_GITHUB_TOKEN`). Das ist ein
  Fine-grained Personal Access Token, beschränkt auf dieses Repository, mit der Berechtigung
  *Contents: Read-only*.
- Der Host braucht Lesezugriff für `git pull`. Am einfachsten geht das mit einem
  **Deploy Key**: Auf dem Host `ssh-keygen -t ed25519 -f ~/.ssh/paperless_companion` erzeugen,
  den öffentlichen Schlüssel auf GitHub unter *Settings → Deploy keys* (ohne Schreibrecht)
  eintragen und einmalig per SSH klonen:
  ```bash
  GIT_SSH_COMMAND="ssh -i ~/.ssh/paperless_companion" \
    git clone git@github.com:stabmaster1985/paperless-companion.git ~/paperless-companion
  git -C ~/paperless-companion config core.sshCommand "ssh -i ~/.ssh/paperless_companion"
  ```
  Der n8n-Workflow arbeitet danach mit diesem Klon weiter.

### Sofortige Verarbeitung per Paperless-Workflow (optional)

Ohne Webhook gleicht der Companion alle `SYNC_INTERVAL_MINUTES` Minuten ab. Für sofortige
Verarbeitung:

1. In `.env` `WEBHOOK_TOKEN` setzen (z.B. `openssl rand -hex 16`) und neu starten.
2. In Paperless *Workflows → Workflow erstellen*:
   - **Auslöser:** *Dokument hinzugefügt*
   - **Aktion:** *Webhook*
     - URL: `http://<companion-host>:8010/api/webhook/paperless?token=<WEBHOOK_TOKEN>`
     - „Parameter für Body verwenden“: aus
     - Body: `{"doc_url": "{doc_url}"}`
     - Als JSON senden: an
3. Für `{doc_url}` muss in Paperless `PAPERLESS_URL` gesetzt sein. Alternativ funktioniert
   auch ein Body mit `doc_id`. Ohne erkennbare ID stößt der Webhook einen Abgleich an.

Die fertige URL steht im Companion unter **System**.

### Kalender abonnieren

`ICS_TOKEN` setzen und unter **System** die angezeigte URL
(`…/calendar.ics?token=…`) in der Kalender-App abonnieren (iOS, Android/DAVx⁵,
Thunderbird, Outlook). Jede Frist erscheint dort als ganztägiger Termin.

### Schnittstelle für das Firefly Dashboard

Das [Firefly Dashboard](https://github.com/stabmaster1985/firefly-dashboard) zeigt anstehende Zahlungen aus dem
Companion unter „Demnächst fällig“, in der Kontostand-Vorschau und in den Hinweisen. Rechnungen und einmalige Zahlungen
werden so nur an einer Stelle gepflegt – im Companion; das Dashboard liest sie nur.

`API_TOKEN` setzen (in der `.env` oder unter Einstellungen → Zugänge, ein langer Zufallswert, z.B. `openssl rand -hex 32`)
und im Dashboard die Adresse des Companions und dieses Token eintragen. Ohne `API_TOKEN` ist die Schnittstelle aus (403).

```bash
curl -H "Authorization: Bearer $API_TOKEN" "http://companion:8010/api/faellig?tage=60"
# oder: http://companion:8010/api/faellig?tage=60&token=…
```

Nur lesend. Enthalten sind offene Rechnungen mit Fälligkeit bis heute + `tage` (Standard 60, höchstens 366) –
überfällige immer, auch Lastschriften und Rechnungen ohne Dokument; Betrag ist der Rest nach Teilzahlungen –, außerdem
Nachzahlungen aus Bescheiden und die jeweils nächste Vorauszahlung. Verträge/Abos, Kündigungsfristen und Garantien
nicht. Antwort (sortiert nach `faellig`):

```json
{"version": 1, "stand": "2026-12-01T10:00:00+01:00", "posten": [
  {"key": "invoice:12", "art": "rechnung", "titel": "Malerbetrieb Muster", "empfaenger": "Malerbetrieb Muster GmbH",
   "betrag": 480.0, "faellig": "2026-12-15", "ueberfaellig": false, "zahlungsart": "transfer",
   "iban": "DE00 1234 5678 9000 0000 00", "rechnungsnr": "R-2026-0815", "teilbezahlt": false,
   "ohne_dokument": false, "link": "/documents/123"}]}
```

`art`: `rechnung` | `nachzahlung` | `vorauszahlung`; `zahlungsart`: `transfer` | `debit` | `other`; `betrag`, `iban`,
`rechnungsnr`, `empfaenger` sind `null`, wenn unbekannt; `link` ist ein Pfad im Companion; `key` bleibt über Aufrufe
gleich (z.B. für „ausgeblendet“ im Dashboard). Mit `&ohne_datum=1` kommen zusätzlich offene Rechnungen ohne
Fälligkeit mit, und zwar mit `"faellig": null` und `"ueberfaellig": false` am Ende der Liste (ohne den Parameter
bleibt die Antwort wie bisher).

**Verträge:** `GET /api/vertraege` (gleiches Token) liefert laufende Verträge, Abos und Zahlungspflichten aus Bescheiden –
gekündigte, solange sie laut Kündigungsbestätigung noch laufen; beendete nicht. Verträge und Kündigungsfristen werden
so nur im Companion gepflegt, das Dashboard liest sie und ordnet seine erkannten regelmäßigen Zahlungen über
`empfaenger` (Name in Firefly) zu. Sortiert nach `name`:

```json
{"version": 1, "stand": "2026-12-01T21:47:47+01:00", "vertraege": [
  {"key": "contract:5", "art": "vertrag", "name": "Kfz-Versicherung", "anbieter": "Musterversicherung AG",
   "vertragsnr": "KV-0815", "empfaenger": "Musterversicherung AG", "status": "active", "betrag": 48.2,
   "intervall_monate": 1, "monatlich": 48.2, "naechste_zahlung": "2026-12-02", "kuendigen_bis": "2027-04-30",
   "laufzeit_ende": "2027-05-31", "endet": null, "jederzeit_kuendbar": false, "ohne_dokument": false,
   "link": "/documents/12"}]}
```

`art`: `vertrag` (mit Dokument) | `abo` (ohne Dokument) | `bescheid` (Zahlungspflicht, keine Kündigung; Betrag und
nächster Termin aus dem neuesten Bescheid); `empfaenger`: Firefly-Empfänger des Vertrags, sonst der Empfänger der
zugeordneten Abbuchungen, sonst der Anbieter; `betrag` je Intervall (`intervall_monate` 1/3/6/12), `monatlich`
umgerechnet; `naechste_zahlung` aus den zugeordneten Abbuchungen bzw. dem Bescheid; `kuendigen_bis`, `laufzeit_ende`,
`jederzeit_kuendbar` aus der Fristberechnung; `endet`: Ende laut Kündigungsbestätigung bzw. bei Verträgen, die
automatisch enden; `status`: `active` | `cancelled`. Unbekanntes ist `null`.

### Erinnerungen

`NTFY_URL` (z.B. `https://ntfy.sh/<geheimes-topic>` oder ein eigener Server) und/oder die
SMTP-Daten setzen. Der Companion sendet einmal täglich ab `REMINDER_HOUR` eine
Sammelnachricht für Fristen, die in `REMINDER_DAYS` (Standard 30, 7 und 1 Tag) anstehen,
sowie für überfällige Rechnungen. Unter **System** lassen sich ein Test und eine
Sofortprüfung auslösen.

### Eigene Paperless-Custom-Fields nutzen

Der Companion arbeitet mit deinen vorhandenen Custom Fields. In der `.env` trägst du ein,
welches Feld was bedeutet. Feldtypen werden aus Paperless gelesen. Beispiel:

```env
FIELD_DUE_DATE=bezahlbar bis
FIELD_PAID_ON=bezahlt am
FIELD_COMMENT=Kommentar
FIELD_RELATED=gehört zu
FIELD_SUMMARY=Zusammenfassung KI
```

- **Fälligkeit / bezahlt am / Betrag:** Werte aus Paperless haben Vorrang vor der Erkennung.
  Dokumente mit Fälligkeits- oder Bezahlt-Datum erscheinen sofort als Rechnung, auch ohne
  Analyse. Offene Rechnungen ohne Betrag werden einmal analysiert, um den Betrag zu finden.
  Rechnungen ohne Bezahlt-Datum, die länger als `FIELDS_OPEN_MAX_AGE_DAYS` fällig sind,
  gelten als erledigt, damit alte Belege nicht als überfällig gemeldet werden.
- **Nichts ohne deine Zustimmung:** Der Companion liest Paperless nur. Was er für deine Felder
  vorschlägt (Betrag, bezahlt am, Fristen, Kommentar, Zusammenfassung, Verknüpfungen),
  erscheint unter **Für Paperless** als Gegenüberstellung *Paperless jetzt → Vorschlag*.
  Erst wenn du dort Einträge auswählst und übernimmst, wird geschrieben, und zwar nur die
  ausgewählten Felder. Alle anderen Custom Fields bleiben unverändert. Verworfene Vorschläge
  erscheinen erst wieder, wenn sich der Wert im Companion ändert. Unbekannte Werte werden nie
  vorgeschlagen, sie würden deine Eingaben leeren. Die einzige Ausnahme ist „bezahlt am“,
  wenn du eine Rechnung im Companion wieder auf offen setzt.
- **Kommentar:** wird auf der Dokumentseite angezeigt. Änderungen werden vorgemerkt.
- **gehört zu:** Verknüpfte Dokumente erscheinen auf der Dokumentseite, auch über mehrere
  Ecken. Mit „Als Vorgang übernehmen“ entsteht daraus ein Vorgang. Ein Vorgang schlägt
  verknüpfte Dokumente zum Hinzufügen vor. Fügst du ein Dokument hinzu, wird die Verknüpfung
  in „gehört zu“ vorgeschlagen (`CASES_PROPOSE_LINKS`).
- **KI-Zusammenfassung:** per Knopf auf der Dokumentseite oder automatisch für neue Dokumente
  (`SUMMARY_MODE=new`). Das lokale Modell bekommt den Dokumentanfang, eine feste Gliederung
  (wer, worum, Beträge/Fristen, was zu tun ist) und eine harte Längengrenze. Felder vom Typ
  *Text* fassen in Paperless nur 128 Zeichen, die Zusammenfassung wird passend gekürzt.
  Sie wird im Companion gespeichert und unter „Für Paperless“ zur Übernahme angeboten.

### Belege: Buchungen ohne Beleg

Unter **Belege** prüft der Companion die Firefly-Abbuchungen ab `RECEIPTS_MIN_AMOUNT` (Standard 50 €)
der letzten `RECEIPTS_LOOKBACK_DAYS` Tage: Ist ein Dokument in Paperless zugeordnet (über den
Zahlungsabgleich oder von dir)? Sonst sucht er einen *möglichen Beleg* (Rechnung mit gleichem Betrag in
zeitlicher Nähe, Dokument desselben Absenders um das Buchungsdatum). Du ordnest zu, markierst „kein Beleg
nötig“ oder blendest Empfänger dauerhaft aus. Alles bleibt im Companion; Firefly und Paperless werden
nicht verändert. Geprüft wird stündlich zusammen mit dem Zahlungsabgleich.

### Regeln: Gelerntes und Vorschläge für Paperless

- **Gelernte Felder:** Aus mindestens zwei von dir bestätigten Rechnungen eines Absenders lernt die App
  Zahlungsart, IBAN und Zahlungsziel (≥ 80 % gleich) und belegt neue Rechnungen damit vor (Herkunft
  „Gelernt“). Das spart AI-Abfragen. Jede gelernte Regel lässt sich unter **Regeln** abschalten.
- **Trefferquote:** Beim Bestätigen in der Inbox zählt die App je Quelle (Regel, AI, Gelernt …) und Feld,
  ob der Vorschlag stimmte.
- **Korrespondent aus Text** (steht ganz oben – ein neues Dokument hat zunächst nur seinen Text): Die App liest
  im Hintergrund, nur lesend und ohne AI, Textmerkmale aller Dokumente – IBAN, USt-IdNr., Web-/E-Mail-Domain,
  Kunden-/Vertragsnummer – und speichert nur diese Merkmale. Kommen Merkmale bei mindestens 60 % der
  Dokumente eines Absenders und bei keinem anderen vor, schlägt sie eine Zuordnung am Korrespondenten vor
  (regulärer Ausdruck, IBAN auch mit Leerzeichen). Die Auswirkung zeigt, wie viele Dokumente erkannt
  würden, welche **ohne Korrespondent** ihn bekämen (zum Korrigieren vormerken) und welche nicht erkannt werden.
  Deine eigenen IBANs aus Firefly und mit „gehört mir – ignorieren“ markierte Merkmale werden nie verwendet.
  `TEXT_SCAN_ENABLED=false` schaltet das Lesen ab.
- **Prüf-Tag:** Mit `RULES_REVIEW_TAG` (z.B. „Zu prüfen“) nimmt jede Regel-Anleitung diesen Tag mit auf –
  neue Dokumente sind dann markiert, bis du sie angesehen und den Tag entfernt hast.
- Jede Regelart hat eine eigene Farbe, jede Regel ist ein zuklappbarer Block.
- **Regelvorschläge aus deinem Archiv** (inkl. Vorgemerktem, ohne Jahres-Tags und verworfene Tags):
  - *Korrespondent → Tags/Typ* und *Dokumenttyp → Tags*: ab 5 Dokumenten zu 90 % einheitlich → Paperless-Workflow
    („Dokument hinzugefügt“ + Filter „Hat Korrespondent“/„Hat Dokumenttyp“ → Zuweisung).
  - *Stichwort im Titel → Tags/Typ*: ab 5 Dokumenten zu 85 % einheitlich (nicht, wenn das Stichwort ohnehin an
    einem Absender hängt) → Zuordnung am Tag/Typ („Irgendein Wort“). Die App zeigt die heutige Zuordnung des Tags.
  - Du passt jede Regel an, siehst die Auswirkung auf deine bisherigen Dokumente und gibst sie frei; danach
    zeigt die App die Klick-Anleitung und den API-Inhalt. Anlegen tust du die Regel selbst – oder, wenn unter
    Einstellungen → Regeln eingeschaltet (`RULES_CREATE_ENABLED=true`), mit **„In Paperless anlegen“**: Der Companion
    sendet genau den gezeigten API-Inhalt (Workflow bzw. Zuordnung am Korrespondenten/Tag/Typ) und markiert die Regel
    als angelegt. Fehlende Tags/Korrespondenten/Typen meldet er oder legt sie auf Wunsch mit an. Nie automatisch, nur
    auf deinen Klick; dafür braucht der Paperless-Benutzer Schreibrecht – am besten ein eigenes Token nur dafür
    (`RULES_WRITE_TOKEN`).
- **Absender fraglich:** Bei Korrespondenten-Regeln prüft die App die Merkmale im Text (IBAN, Kundennr. …). Gehören
  sie zu einem anderen Absender (laut dessen Regel „Korrespondent aus Text“), steht das Dokument nicht unter „Schon
  passend“, sondern unter „Absender fraglich“ – mit dem passenden Absender zum Vormerken. Text-Regeln entstehen auch,
  wenn einzelne Dokumente des Absenders falsch zugeordnet sind (bis 25 % Fremdtreffer).
- **Ausreißer:** Dokumente, die ein Muster erfüllen, aber anders abgelegt sind (vermutlich falsch einsortiert).
  Auswählen → „zum Korrigieren vormerken“ → erscheinen unter *Für Paperless → Vorgemerkt* (Quelle „Regel“).
- **Auf bestehende Dokumente anwenden:** Eine Paperless-Regel (Workflow) greift nur bei neuen Dokumenten. Für die
  vorhandenen führt „Auf bestehende anwenden …“ zu den abweichenden Dokumenten; „Nur mit Tag“ grenzt z.B. auf die
  noch offenen mit „Inbox“ ein, „alle anhaken“ → „Regel anwenden (vormerken)“. Vorhandene Tags bleiben, es wird nur
  ergänzt bzw. der Typ gesetzt; übertragen wird wie immer erst unter *Für Paperless*.
- **Ähnliche Namen:** fast gleich geschriebene Tags/Korrespondenten/Typen (z.B. „Kfz“/„KFZ“), die vermutlich doppelt angelegt sind.

### Bedienung

- **Menü** in Erledigen / Überblick / Archiv / System; am Handy eine feste Leiste unten (Übersicht, Inbox,
  Für Paperless, Belege, Mehr).
- **Startseite** mit Kacheln „Heute zu tun“: Inbox, offene und vorgemerkte Vorschläge, fehlende Belege,
  Regel-Vorschläge, nächste Frist.
- **Vorschläge durchgehen** (`/review`): ein Dokument nach dem anderen mit Vorschau, Tasten V/X/S.
- **Prüfseite:** Strg/Cmd+Enter bestätigt (und öffnet das nächste), Esc führt zur Inbox; am Handy lässt
  sich die Vorschau ausblenden, die Knöpfe bleiben unten sichtbar.
- **Regeln im Testbetrieb:** Ab der Freigabe prüft die App jede Regel an neuen Dokumenten und zeigt richtig/falsch.
  Bestehende Workflows und Zuordnungen werden aus Paperless gelesen; umgesetzte Vorschläge sind markiert,
  gefundene freigegebene Regeln gelten automatisch als angelegt.

### Hilfe in der App

Oben auf jeder Seite klappt „ⓘ So funktioniert …“ eine kurze Erklärung auf; **Hilfe** im Menü
erklärt Ablauf, Begriffe und alle Seiten. Kleine **?**-Symbole und Tooltips an Knöpfen und
Kennzeichen erklären einzelne Elemente. Der Schalter **ⓘ Hilfe** (oben, am Handy unten in der Leiste) blendet an allen
Knöpfen mit Erklärung ein ⓘ ein – antippen oder drüberfahren zeigt, was der Knopf tut, ohne ihn auszulösen.

![Hilfe-Modus: Erklärung zu einem Knopf](docs/screenshots/hilfe-knoepfe.png)

 Kästen lassen sich per Klick auf ihre Überschrift auf-
und zuklappen; der Zustand wird je Seite im Browser gemerkt. Die Texte stehen zentral in
`app/help.py`.

### Einstellungen in der App

Fast alle Werte der `.env` lassen sich unter **Einstellungen → Weitere Einstellungen** ändern
(Verbindungen zu Paperless, Ollama und Firefly, AI-Zeitfenster, Feldnamen, Erinnerungen, Updates …).
Die Seite ist mit den Werten aus der `.env` vorbelegt; gespeichert werden nur Abweichungen. Sie
haben Vorrang, gelten sofort (Verbindungen werden neu aufgebaut) und sind mit „App“ markiert –
„zurücksetzen“ nimmt wieder den Wert aus der `.env`. Tokens und Passwörter werden nie angezeigt;
leer lassen heißt unverändert. Nur `DATA_DIR`, `SECRET_KEY` und `APP_PASSWORD` bleiben in der `.env`.

### Verträge auch in Paperless

Laufzeit, Kündigungsfrist und Monatsbeitrag stehen zunächst nur im Companion. Mit drei optionalen Feldern
(*Einstellungen → Paperless-Felder*: „Vertrag: Monatsbeitrag“, „Vertrag: Beginn“, „Vertrag: Laufzeit und
Kündigungsfrist“) werden sie beim Übertragen mitgeschrieben – die Konditionen als lesbarer Text wie
„Laufzeit 24 Monate · verlängert sich um 12 Monate · Kündigungsfrist 3 Monate zum Laufzeitende“. Nach einer
Neuinstallation baut der Companion die Verträge daraus wieder auf.

### Sicherung

Alles, was du im Companion erfasst, steht in seiner Datenbank im Datenordner. Täglich (Standard 3 Uhr) wird eine
Sicherung angelegt, die letzten 14 bleiben (`BACKUP_HOUR`, `BACKUP_KEEP`, `BACKUP_DIR` – am besten ein eigenes Volume).
Unter *System → Nur im Companion* siehst du, was nur im Companion steht, kannst sichern, herunterladen und
wiederherstellen.

### Leserechte für den Companion-Benutzer

Gehören Dokumenttypen, Korrespondenten oder Tags einem anderen Paperless-Benutzer (z.B. admin),
sieht der Companion sie nicht (Hinweis unter **Einstellungen**). Freigeben ohne alles
einzeln anzuklicken: Companion-Benutzer in eine Gruppe (z.B. `ReadOnly`) aufnehmen, der Gruppe
unter *Benutzer & Gruppen* „Anzeigen“ für Dokument, Dokumenttyp, Korrespondent, Tag geben und
dann einmal mit einem **Admin-Token**:

```bash
curl -fsSLO https://raw.githubusercontent.com/stabmaster1985/paperless-companion/main/scripts/paperless_grant_view.py
python3 paperless_grant_view.py --url http://PAPERLESS:8000 --token ADMIN_TOKEN --group ReadOnly --dry-run
python3 paperless_grant_view.py --url http://PAPERLESS:8000 --token ADMIN_TOKEN --group ReadOnly
```

Bestehende Rechte bleiben erhalten (merge). `--documents` gibt zusätzlich alle Dokumente frei.
`--group` lässt sich mehrfach angeben (`--group ReadOnly --group "Normaler Benutzer"`).
Einen Eigentümer setzt `--owner admin`; einen schon eingetragenen Eigentümer ersetzt Paperless nur
zusammen mit `--replace` – dann gelten genau die angegebenen Rechte (Bearbeiten nur für
`--change-group`). Danach in der App unter **Einstellungen** „Archiv-Index neu einlesen“.

Damit **neue Dokumente** gleich sichtbar sind (Paperless gibt sie standardmäßig nur dem Benutzer,
der sie hochlädt), in Paperless unter *Workflows* einen Workflow anlegen:
Auslöser „Dokument hinzugefügt“ (ohne Filter), Aktion „Zuweisung“ → *Berechtigungen* →
„Eigentümer“ = `admin` (optional) und „Anzeigen: Gruppen“ = `ReadOnly` (ggf. weitere Gruppen).

### Metadaten-Vorschläge: Titel, Tags, Korrespondent, Dokumenttyp

Wenn ein Dokument ohnehin analysiert wird, schlägt die App auch Paperless-Metadaten vor.
Der Ablauf hat drei Schritte, und nur der letzte schreibt nach Paperless:

1. **Vorschlag** – aus dem Verlauf und/oder per AI (siehe unten).
2. **Vormerken oder verwerfen** – speichert deine Entscheidung nur im Companion. So kannst du
   in Ruhe sammeln und beobachten, wie gut die Vorschläge sind.
3. **Übertragen** – unter **Für Paperless → Vorgemerkt** einzeln, ausgewählt oder alle auf einmal.
   Bei vielen Vormerkungen hilft **In Paketen übertragen**: eine Art nach der anderen
   (empfohlen: Korrespondenten → Dokumenttypen → Titel → Tags) und je Paket 20 (Probe), 50, 100, 250
   oder alle Dokumente; danach steht in der Meldung, wie viel von dieser Art noch übrig ist.
   Tags werden dabei nur ergänzt, vorgemerkte neue Tags erst jetzt in Paperless angelegt.

Woher die Vorschläge kommen:

- **Verlauf** (ohne AI, kostet nichts): Tragen mindestens die Hälfte der übrigen Dokumente
  desselben Korrespondenten einen Tag (bzw. 60 % denselben Dokumenttyp), wird er vorgeschlagen.
- **AI**: Das lokale Modell liest den Dokumentanfang und wählt Tags, Korrespondent und
  Dokumenttyp **nur aus deinen vorhandenen** Listen (per JSON-Schema erzwungen). Neue Tags
  (höchstens zwei) sind als „neuer Tag“ markiert. Dazu kommt ein sprechender Titel.

**Die App lernt schon aus Vorgemerktem**, nicht erst aus dem, was in Paperless steht:

- Vorgemerkte Tags, Korrespondenten und Dokumenttypen zählen für den Verlauf so, als
  stünden sie bereits in Paperless. Vorgemerkte neue Tags kann die AI danach wie vorhandene
  wählen, damit gleiche Dokumente denselben neuen Tag bekommen.
- Vorgemerkte (und von dir geänderte) Titel bekommt die AI als Stilbeispiele, gleicher Absender zuerst.
- Verworfene Tags schlägt die App für denselben Korrespondenten nicht mehr vor.

**Wie gut ist das?** Die Seite „Für Paperless“ zeigt je Quelle (AI/Verlauf) und Art
(Tag, Titel, …), wie oft du übernommen, geändert oder verworfen hast, als Trefferquote.

Unter „Offene Vorschläge“ stehen nur nützliche Unterschiede: fehlende Tags, ein Titel nur,
wenn der jetzige nichtssagend ist („Scan_0012“, Dateiname), Korrespondent/Typ nur, wenn sie
fehlen. Alle Abweichungen zeigt die Dokumentseite im Abschnitt „Paperless-Metadaten“; dort
kannst du den Titel vor dem Vormerken ändern.

Der **Archiv-Check** auf „Für Paperless“ zählt Dokumente ohne Tags, mit nichtssagendem Titel
oder ohne Korrespondent. Über den Filter „Hinweis“ in der Dokumentliste wählst du sie gezielt
aus und klickst „Metadaten für ausgewählte vorschlagen“.

`META_MODE=new` (Standard) erzeugt Vorschläge automatisch für neu analysierte Dokumente,
`manual` nur auf Anforderung, `off` schaltet die Funktion ab. Die Vorschläge laufen in derselben
Warteschlange wie die Analysen (Pause, `LLM_ACTIVE_HOURS`); mit qwen2.5:3b auf der CPU dauert
einer etwa eine Minute. Ohne Ollama gibt es nur Vorschläge aus dem Verlauf.

### Zahlungsabgleich mit Firefly III

`FIREFLY_URL` und `FIREFLY_TOKEN` setzen. Das Token ist ein persönliches Zugangstoken aus
*Optionen → Profil → OAuth*. Der Companion liest stündlich die Abbuchungen und vergleicht sie
mit offenen Rechnungen. Zum Kontrollieren ist jede gefundene Buchung verlinkt (Rechnungsliste,
Dokumentseite, „Für Paperless“): direkt in Firefly und – wenn `FIREFLY_DASHBOARD_URL` gesetzt
ist – in deinem Firefly-Dashboard, gefiltert auf den Buchungstag.

| Indiz | Punkte |
|---|---|
| Betrag stimmt (Pflicht) | 50 |
| Rechnungsnummer im Verwendungszweck oder in den Notizen | +40 |
| Empfänger-IBAN stimmt | +30 |
| Empfängername passt zum Aussteller | +20 |
| Zahlung vor Fälligkeit | +5 |

- Ab 60 Punkten erscheint ein Vorschlag unter **Rechnungen** („Bezahlt“ oder „passt nicht“).
- Passt nur der Betrag, wird nur vorgeschlagen, wenn genau eine Buchung infrage kommt.
- Mit `FIREFLY_AUTO_ACCEPT=true` werden Treffer ab 90 Punkten (Betrag plus Rechnungsnummer
  oder IBAN) direkt als bezahlt markiert.
- Jede Buchung wird höchstens einer Rechnung zugeordnet. Lastschriften werden ebenfalls erkannt.
- **Auch für die Inbox:** Direkt nach der Analyse einer Rechnung, die geprüft werden muss, und bei
  jedem stündlichen Abgleich sucht der Companion die passende Abbuchung. Auf der Prüfseite steht
  dann „In Firefly gefunden“. Status, „Bezahlt am“ und gegebenenfalls der Betrag sind daraus
  vorbelegt und mit der Quelle „Firefly“ gekennzeichnet. Fehlt der Betrag im Dokument, genügt
  die Rechnungsnummer im Verwendungszweck (oder IBAN plus Empfänger), und der Betrag kommt aus
  der Buchung. Übernommen wird erst beim Bestätigen.

### Vorgänge

Unter **Vorgänge** oder direkt auf einer Dokumentseite einen Vorgang anlegen und weitere
Dokumente hinzufügen, per Suche im Archiv-Index oder per Paperless-ID. Notizen mit Datum
ergänzen den Zeitstrahl, z.B. „Telefonat mit Versicherung“. Eine **Wiedervorlage** erscheint
im Dashboard und im Kalender-Feed und wird am Fälligkeitstag als Erinnerung gesendet.

### Steuer-Export

In Paperless den Tag `Steuer` vergeben. Kategorien entstehen über Tags wie
`Steuer: Werbungskosten` oder `Steuer/Spenden`, sonst gilt der Dokumenttyp als Kategorie.
Unter **Steuer** stehen die Belege pro Jahr mit Summen aus den erfassten Rechnungsbeträgen.
Belege, die zu einem anderen Jahr gehören (z.B. die Nebenkostenabrechnung 2025, erstellt im
Jahr 2026), lassen sich pro Dokument umstellen oder ausschließen. Das ZIP enthält einen
Ordner je Kategorie, Dateinamen wie `2025-03-01_Firma_Titel_123.pdf` und eine CSV-Übersicht,
die sich direkt in Excel öffnen lässt.

### Aufbewahrungsfristen

Der Companion gleicht einmal täglich die Metadaten des **gesamten Archivs** ab. Dabei wird
nichts analysiert, er übernimmt nur Titel, Typ, Datum und Tags. Unter **Aufbewahrung** legst
du Regeln fest:

- **Trifft zu bei:** Dokumenttyp, Tag oder Art (Rechnung, Vertrag, Garantie)
- **Frist:** z.B. 3 oder 10 Jahre, oder 0 = dauerhaft
- **Fristbeginn:** Ende des Kalenderjahres, Dokumentdatum oder Vertragsende

Treffen mehrere Regeln zu, gilt die längste Frist. Offene Rechnungen, laufende Verträge und
Garantien sowie manuell gesperrte Dokumente werden nie vorgeschlagen.

Fällige Dokumente lassen sich in Paperless mit dem Tag `Löschkandidat` markieren (Standard)
oder dauerhaft behalten. Direktes Löschen ist nur mit `RETENTION_DELETE_ENABLED=true` und
nach Eintippen von „LÖSCHEN“ möglich. Gelöschte Dokumente landen im Papierkorb von
Paperless. Jede Aktion wird protokolliert.

Die mitgelieferten Regeln sind Beispiele für Privathaushalte und keine Rechtsberatung.

## Home Assistant (MQTT)

Optional sendet der Companion seine wichtigsten Kennzahlen per MQTT an den Broker im Heimnetz. Über die
**MQTT-Discovery** legt Home Assistant das Gerät **„Paperless Companion“** mit allen Sensoren selbst an – ohne YAML,
ohne Neustart, ohne API-Token. Standardmäßig ist das aus; ohne Broker arbeitet die App wie bisher, und ist der
Broker nicht erreichbar, verbindet sie sich im Hintergrund mit Wartezeit neu (5 s bis 5 min).

**Einschalten** in der `.env` (oder in der App unter *Einstellungen → Home Assistant (MQTT)*):

```env
MQTT_ENABLED=true
MQTT_HOST=192.168.0.102
PUBLIC_URL=http://192.168.0.114:8010
```

| Variable | Standard | Bedeutung |
|---|---|---|
| `MQTT_ENABLED` | `false` | MQTT-Export ein/aus |
| `MQTT_HOST`, `MQTT_PORT` | –, `1883` | Broker |
| `MQTT_USER`, `MQTT_PASSWORD` | leer | optional |
| `MQTT_BASE_TOPIC` | `paperless_companion` | Präfix für Status und Daten |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | Home-Assistant-Standard |
| `MQTT_PUBLISH_INTERVAL` | `900` | Sekunden zwischen regelmäßigen Veröffentlichungen |
| `PUBLIC_URL` | leer | Adresse des Companion, für `configuration_url` und Dokument-Links |

**Topics** (alle retained):

| Topic | Inhalt |
|---|---|
| `paperless_companion/status` | `online` / `offline` (Last Will) |
| `paperless_companion/state` | Kennzahlen als JSON (siehe unten) |
| `paperless_companion/rechnungen` | bis zu 15 offene Rechnungen nach Fälligkeit (Attribute von „Offene Rechnungen“) |
| `paperless_companion/fristen` | bis zu 15 kommende Fristen (Attribute von „Fristen (30 Tage)“) |
| `homeassistant/<komponente>/paperless_companion/<objekt>/config` | Discovery-Configs |

Gesendet wird nach jedem Abgleich, nach Änderungen in der App (z.B. Rechnung bezahlt, Vorschlag vorgemerkt),
nach Analysen und zusätzlich alle `MQTT_PUBLISH_INTERVAL` Sekunden. Startet Home Assistant neu
(`homeassistant/status` = `online`), werden alle Configs und Werte neu gesendet.

```json
{"offene_rechnungen": 3, "offene_rechnungen_summe": 412.8, "ueberfaellige_rechnungen": 1,
 "naechste_faelligkeit": "2026-11-12", "naechste_faelligkeit_titel": "Stadtwerke", "naechste_faelligkeit_betrag": 89.0,
 "fristen_30_tage": 2, "naechste_frist": "2026-11-30", "naechste_frist_titel": "Handyvertrag",
 "garantien_30_tage": 0, "erstattungen_offen": 1, "erstattungen_summe": 54.2, "zur_pruefung": 7,
 "letzter_sync": "2026-11-05T09:30:00+01:00"}
```

Die Werte kommen aus derselben Logik wie die Übersicht: offene Rechnungen ohne Lastschriften, Fristen =
Kündigungsfristen, Vertragsenden und Wiedervorlagen, Erstattungen = „Geld erwartet“, „zur Prüfung“ = Dokumente
in der Inbox plus offene Metadaten-Vorschläge.

**Entitäten:** Offene Rechnungen (+ Summe), Überfällige Rechnungen, Nächste Fälligkeit, Fristen (30 Tage),
Nächste Frist, Garantien laufen ab (30 Tage), Offene Erstattungen, Vorschläge zur Prüfung, Letzter Abgleich,
Binärsensor „Rechnung überfällig“ und der Knopf **„Jetzt abgleichen“** (`paperless_companion/cmd/sync`).

**Als bezahlt markieren aus Home Assistant:** `paperless_companion/cmd/bezahlt` mit `{"doc_id": 1234}` markiert die
Rechnung wie „Bezahlt“ in der App. Rechnungen ohne Dokument haben keine `doc_id` – dafür steht in der Liste
`rechnung_id`, also `{"rechnung_id": 17}` senden (geht für jede Rechnung; `url` führt dann zur Rechnung im Companion,
wenn `PUBLIC_URL` gesetzt ist). Nach Paperless geht dabei – wie sonst auch – nichts ohne deine Zustimmung unter
„Für Paperless“. Den Verbindungsstatus zeigt die Systemseite.

## Zuordnung der Dokumente

1. Dokumenttyp in Paperless. Am einfachsten legst du das unter **Einstellungen** fest:
   Die Seite liest alle Dokumenttypen aus Paperless, und du wählst je Typ Rechnung,
   Vertrag, Garantie oder „nicht auswerten“ (und ob er steuerrelevant ist). Die
   Auswahl wird in der App gespeichert und hat Vorrang vor `DOCTYPES_INVOICE`,
   `DOCTYPES_CONTRACT`, `DOCTYPES_WARRANTY` und `TAX_DOCTYPES` aus der `.env`, die nur
   noch als Startwerte dienen.
2. Sonst Schlüsselwörter in Titel und Text („Rechnungsnummer“, „Vertrag“ + „Laufzeit“ …).
3. In der Oberfläche kann die Art jederzeit manuell geändert werden. Das Dokument wird dann
   neu analysiert.

Beim ersten Start werden Dokumente der letzten `INITIAL_SYNC_DAYS` Tage analysiert. Danach
folgt jedes neue oder geänderte Dokument automatisch. Alle übrigen stehen als „nur Index“ in
der Liste **Dokumente**. Dort kannst du nach Tag, Paperless-Dokumenttyp, Korrespondent,
Zeitraum, Paperless-IDs (`12, 15-20`), Art, Status und Methode filtern. Mit **„Alle gefilterten
analysieren“** oder per Häkchen werden die Dokumente in die Warteschlange gestellt. Bereits
bestätigte Dokumente werden dabei übersprungen, außer du setzt das Häkchen „auch bereits
bestätigte“.

**Last begrenzen:** Analysiert werden automatisch nur neue und kürzlich geänderte Dokumente,
alles andere erst nach deiner Auswahl. Die AI wird nur für Felder gefragt, die die Regeln nicht
sicher finden. Zusätzlich gibt es drei Bremsen:
- `LLM_ACTIVE_HOURS=22-6`: Die AI läuft nur nachts, tagsüber arbeiten nur die Regeln.
- `OLLAMA_NUM_THREAD=2`: Ollama nutzt höchstens zwei CPU-Threads.
- Unter **System → Warteschlange** kannst du die Analyse **anhalten** oder die Warteschlange
  **leeren**.

**Methode:** Die Spalte zeigt, womit die Werte ermittelt wurden: *Regeln*, *Regeln + AI*,
*nur Regeln (AI nicht erreichbar)*, *aus Paperless-Feldern* oder *nicht analysiert*. Auf der
Dokumentseite steht an jedem Feld außerdem die Quelle mit der Sicherheit.

**Neue Erkennung, kein neues Scannen:** Die OCR bleibt in Paperless. Wird die Erkennung im
Companion erweitert (neue Felder, bessere Regeln), steigt die Analyse-Version. Unter **System**
steht dann, wie viele nicht bestätigte Dokumente mit einer älteren Version analysiert wurden,
mit einem Knopf zum Neu-Analysieren. Bestätigte Dokumente bleiben unangetastet.

## Fristberechnung

- `Kündigung bis` ist der letzte Tag, an dem die Kündigung **beim Anbieter eingegangen**
  sein muss.
- Bei verpasster Frist rechnet der Companion automatisch mit der nächsten Verlängerungsperiode.
- „Läuft unbefristet weiter“: Nach der Mindestlaufzeit wird das frühestmögliche Vertragsende
  bei Kündigung heute angezeigt. Für Verbraucherverträge ab dem 01.03.2022 ist das nach
  § 309 Nr. 9 BGB meist der Fall (Kündigungsfrist 1 Monat).
- Die Berechnung ist eine Hilfe, keine Rechtsberatung. Im Zweifel den Vertrag prüfen.

## Entwicklung

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload
```

Die Tests laufen auf GitHub bei jedem Push nach `main` und bei Pull Requests automatisch
(`.github/workflows/tests.yml`, Python 3.12 wie im Docker-Image). Schlägt ein Lauf fehl, schickt GitHub eine E-Mail.

Aufbau:

| Datei | Inhalt |
|---|---|
| `app/extraction/rules.py` | Regelbasierte Extraktion |
| `app/extraction/llm.py` | Gezielte LLM-Abfragen und Prüfung der Antworten |
| `app/deadlines.py` | Fristenberechnung für Verträge |
| `app/pipeline.py` | Abgleich, Klassifizierung, Übernahme, Rückschreiben |
| `app/payments.py` | Zahlungsabgleich mit Firefly III |
| `app/api.py` | Schnittstellen `/api/faellig` (anstehende Zahlungen) und `/api/vertraege` (Verträge) als JSON |
| `app/cases.py` | Vorgänge und Zeitstrahl |
| `app/tax.py` | Steuer-Export |
| `app/retention.py` | Aufbewahrungsregeln |
| `app/version.py`, `app/gitinfo.py` | Version und Update-Prüfung |
| `n8n/paperless-companion-update.json` | n8n-Workflow für Updates per SSH |
| `app/worker.py` | Hintergrund-Thread (Abgleich, Warteschlange, Index, Zahlungen, Erinnerungen) |
| `app/main.py` | App-Aufbau: Start, Anmeldung, Übersicht, gemeinsame Helfer für die Seiten |
| `app/routes/*.py` | Seiten und Aktionen nach Bereichen: `documents`, `invoices`, `contracts`, `receipts`, `paperless` (Für Paperless, Regeln, Serien), `system` (Einstellungen, Aufbewahrung, Kalender, Schnittstellen) |

Die Daten liegen in einer SQLite-Datei unter `DATA_DIR`. Zum Sichern genügt dieses
Verzeichnis.

## Ideen für später

- Abgleich mit Kontoauszügen als CSV (ohne Firefly III)
- Optionale Cloud-API, pro Dokumenttyp freischaltbar
- Haushaltsnahe Dienstleistungen (§ 35a EStG): Arbeitskosten aus Handwerkerrechnungen erkennen

## Unterstützen

Dir hilft der Paperless Companion? Über eine kleine Unterstützung freue ich mich sehr –
sie fließt in die Weiterentwicklung:

[![Unterstützen mit PayPal](https://img.shields.io/badge/Unterst%C3%BCtzen-PayPal-00457C?logo=paypal&logoColor=white)](https://www.paypal.me/FrankTylinski)
**[paypal.me/FrankTylinski](https://www.paypal.me/FrankTylinski)**
