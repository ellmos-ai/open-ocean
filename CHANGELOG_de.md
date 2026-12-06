# Änderungsprotokoll

## Unveröffentlicht — 2026-12-05

### Behoben: Das Wheel liefert `ocean_resources` nicht mehr mit

- Das Wheel enthielt die repo-eigene Kopie von `ocean_resources`. Neben dem echten Paket `ocean-resources` installiert, hat diese Kopie es verdeckt; die Prüfung des gepinnten Ressourcen-Providers beim Verbraucher schlug deshalb fehl.
- Das Wheel enthält jetzt nur noch `tools`. `ocean-resources` ist eine reguläre Abhängigkeit, gepinnt auf den Tag `v0.2.0`, ab Python 3.11.
- Die Kopie im Repository nutzt weiterhin die Testsuite; sie wird nicht mehr installiert.
- Neuer langsamer Test: baut das Wheel und prüft, dass es kein `ocean_resources/` enthält und die Abhängigkeit deklariert.

## Unveröffentlicht — 2026-11-24

### Dokumentation & World-Set-Parität (A16, A18)

- `README.md`, `README_de.md`, `docs/CORE.md`, `docs/README.{de,en}.md`, `llms.txt`, `SKILL.md` und `tools/help_projection.py` (`EXPECTED_CLI_SUBCOMMANDS`) empirisch auf alle 16 Hauptbefehle von `ocean.py` (`plan`, `up`, `start`, `status`, `stack-status`, `inspect`, `gui`, `authority`, `task`, `tasks`, `agents`, `sessions`, `chat`, `console`, `user`, `down`) abgeglichen sowie einen hostgebundenen `doc-keeper`-Fallbackpfad auf `Path.home()` umgestellt.
- `languages`- und `docs`-Metadaten in `ellmos-module.v2.json` ergänzt und die Agentenskill-Spezifikation (`SKILL.md` + `docs/SKILL.{en,es,fr,pt,ru,zh,ja,ar,hi,bn}.md`, `pyproject.toml` Wheel-`data-files`, `SUPPORTED_HELP_LOCALES` und `architecture/doc-freshness-and-claims.v1.json`) auf das vollständige 11-Sprachen-World-Set (`de, en, es, fr, pt, ru, zh, ja, ar, hi, bn`) ausgebaut.

## Unveröffentlicht — 2026-11-07

### Ergänzt (PB-10, #3993)

- Agenten-Bibliothek: Modul-Rollen werden aus Geschwisterordnern, **zusätzlich** aus konfigurierbaren Modulwurzeln
  (`OCEAN_MODULE_ROOTS`, `extra_roots`) **und** aus installierten Paketen mit `ellmos-module.v2.json`
  (`importlib.metadata`) gefunden. Jede Vorlage trägt `origin` (`builtin` | `manifest`), `module_id` und bei Manifesten
  `manifest_path` / `found_via`. `source` bleibt unverändert (die GUI liest es).
- Soll-Rollenliste als Datenquelle (`config/agent_library_expected_roles.json`): jede Soll-Rolle steht im Katalog
  (`maps_to`) oder mit Grund in `exceptions[]`. Alle Ausnahmen tragen „Vorschlag, Nutzerbestätigung offen“; welche
  Legacy-Rollen entfallen, entscheidet der Nutzer.
- `/api/agenten/library` liefert zusätzlich `counts` (ocean_roles, module_roles, modules, templates, exceptions,
  expected, covered, module_pending, uncovered), `role_exceptions[]` (`origin: legacy`), `expected_roles` und
  `module_manifests[]`; der GUI-Kopf braucht keine Festzahl mehr.

## Unveröffentlicht — 2026-10-13

- Offline-Kern `ocean_resources` ergänzt: generische Steckplätze/Slotanfragen, ein
  hostlokaler Schreiber, gebundene Zuteilungen, sichere Übergabe, Fairness und begrenzter Override.
- Injizierte BACH-Fassade, Hybrid-Planungspointer und Compute-Executor-Port ergänzt;
  bestehende Modell-Steckplatz- und asynchrone Inferenz-Gate-Verträge bleiben Adapter.
- Nur lesendes JSON-Manifest und ausdrückliche synthetische Fixture-Demonstration mitgeliefert,
  samt Checkpoint-/Exit-/Resume-Tests und eigenem Dummy-Kind. Reale Zulassung, BACH-IN,
  Queuemigration, Neustart-Recovery und Live-Cutover bleiben gesperrte Gates.

*[English](CHANGELOG.md)*

## Unveröffentlicht — 2026-10-10

### Hinzugefügt

- Doku-Regelkreis-Vertrag `architecture/ocean-doc-loop.v1.json` (Zustände trigger_planned, task_created, executed, corrected, reviewed, repaired mit Pflichtbelegen), Prüfer `tools/check_doc_loop_contract.py`, positive und negative Fixtures und Tests. Nur Vertrag und Fixtures, keine Laufzeit.
- Plugin-Aktivierungsvertrag `architecture/plugin-activation.v1.json` (Zustände plugged, unplugged, pending_restart, unknown, error mit Pflichtbeleg Rücklesen; Flag-only, Default-True und Fremdhost-Schreiben werden abgelehnt), Prüfer `tools/check_plugin_activation_contract.py`, positive und negative Fixtures und Tests. Nur Vertrag und Fixtures, kein Writer, keine Laufzeit.

## Unveröffentlicht — 2026-09-29

### Dokumentation

- Testabdeckungs-Badges und Verifikationsnachweise in `README.md`, `README_de.md` und `llms.txt` auf die gemessene Suite (263 bestanden, 27 übersprungen auf Windows am 2026-09-29) synchronisiert, inklusive der neuen Vertragstests aus S6 (Task-Union), S7 (Memory-Transit) und S8 (Skills-Projektion).

## Unveröffentlicht — 2026-09-27

### Geändert

- Die öffentliche README (EN/DE) beschreibt jetzt, was open-ocean ist, woher es kommt
  (Bach → Rinnsal → Ozean), Garantien, Schnellstart, Status und Mitmachen. Interne
  Produktgrenzen, der Entwicklungs-Bauplan, Host-Abnahmeprotokolle und Freigabe-Gates liegen jetzt
  im privaten Rezept-Repository der Entwickler; dort ist nichts gelöscht. `INV-GATE-07` und
  `INV-PARITY-08` sind keine öffentlichen Garantien mehr. Die Liste verwandter Projekte enthält
  nur noch öffentliche, existierende Repositories, und die README nennt `ellmos-ai/bundles` nicht
  mehr privat.
- Ältere Einträge unten enthalten keine Host-Pfade und Prozessnummern mehr.

### Hinzugefügt

- BACH-Paritätsbeleg: Use Case `k9.dbsync.sync-roundtrip` (Host B führt einen vollständigen
  Sync aus, Host A zieht ihn zurück) ist in BACH-nativem ProSync, BACH über seine
  sqlite-transit-sync-Naht und OCEANs direkter Modulnutzung identisch. Die Zeile `dbsync` bleibt
  `partially-evidenced`; abgedeckt sind push, pull und sync (3 von 9).
- Versionierte private Architektur-Schemas unter `architecture/` ergänzt:
  `default-source-pins.v1.json`, `component-bindings.v1.json` und
  `registry-bindings.v1.json`. Der `bach`-`ResearchAgent` nutzt
  `default-source-pins.v1.json` mit fail-closed-Defaults (`enabled=[]`,
  `blocked=["perplexity"]`, `global_blocked=["perplexity"]`) und prüft alle Schema-IDs.

## Unveröffentlicht — 2026-09-17

### Behoben

- Der POSIX-Laufzeit-Kindprozess wird in eine eigene Session/Prozessgruppe eingefasst. Der
  authentifizierte Stopp signalisiert jetzt die vollständige Gruppe, eskaliert innerhalb eines
  gemeinsamen begrenzten Zeitbudgets von SIGTERM zu SIGKILL und schreibt stopped nicht, solange
  die Gruppe noch nicht leer ist. Fehlende oder veränderte Fences brechen geschlossen ab;
  Provider-setsid()/Daemonisierung und Windows-Job-Object-Eindämmung bleiben ausdrückliche
  Host-Gatter.

### Geprüft

- Windows-Vollsuite: 209 bestanden, 3 übersprungen. Ubuntu-24.04-WSL-Vollsuite: 210 bestanden,
  2 übersprungen, einschließlich eines echten Stopps eines verspätet erzeugten
  Nachkommenprozesses. Ruff, compileall und git diff --check sind sauber.

## Unveröffentlicht — 2026-09-09

### Hinzugefügt

- `ocean inspect` als rein lesenden Adapter zum exakt installierten System-Explorer-Pin ergänzt.
  Der Befehl prüft OCEAN-Installationsbeleg, Binding und Anbieteridentität, delegiert Resolution,
  Ed25519-Belege, Vertrauen und Coverage an die nativen APIs in einem temporären Speicher, weist
  gemischte gültige/ungültige Belegmengen atomar ab und erzeugt deterministisches JSON, nachdem nur
  vier dokumentierte `created_at`-Positionen der Store-Buchhaltung ausgelassen wurden.
- Den ausdrücklichen Transport `ocean inspect --root-only-resolution` für die native Auslassung von
  Subsystemen ergänzt. Resolutionen mit Subsystemen bleiben standardmäßig abgewiesen; erfolgreiche
  Ergebnisse zeigen `projection_scope` und `subsystems_omitted` des Anbieters und begrenzen damit
  den Coverage-Status auf den ausgewiesenen Prüfbereich.

- `ocean start <rolle>` leitet einen autoritativen `roles[]`-Manifesteintrag an
  das Konsolenstartfenster der Unified GUI weiter. Der bestehende Runtime-Pfad
  `ocean start --workspace ...` bleibt unverändert. Fehlt die optionale Konsole,
  fällt der Befehl sichtbar auf task-master, COMA und den Modulstarter zurück;
  `--dry-run` startet keinen Anbieter.
- Den accounts-core-Projektionspublisher und sqlite-transit-sync-Verifier für Finance Assist
  gepinnt und einen OCEAN-Consumer ergänzt, der eine geschlossene Projektion vor der Auswahl der
  erlaubten Kontofelder über unveränderlichen read-only SQLite-Zugriff prüft.
- Fail-closed Tests für Projektionsänderungen und neu auftauchende SQLite-Sidecars ergänzt. Es sind
  weder Live-Daten noch Transportaktivierung, Checkpoint-Speicherung, Rollout oder Cutover enthalten.

### Behoben

- Die öffentliche Repository-Oberfläche entspricht jetzt ihrer tatsächlichen Sichtbarkeit:
  Konkrete Entwicklungsrechner-Kennungen wurden aus ausgelieferter Dokumentation und Fixtures
  entfernt, Instanzpfade durch neutrale Platzhalter ersetzt und veraltete Aussagen über einen
  weiterhin privaten Repository-Aufbau gestrichen.
- `architecture/INSTALLER-TARGET.md` wurde vom Platzhalter vor der Implementierung zum Vertrag des
  implementierten unterstützten Pfads korrigiert; weitere Hostadapter, Upgrades und BACH-Setup-
  Parität bleiben ausdrücklich offen. Beide BACH-Roadmaps und READMEs wurden daran ausgerichtet.
- Der Full-Ocean-Lifecycle-Branch wurde mit der unabhängigen Path-A-Metadaten-/CI-Baseline
  integriert; beide Änderungshistorien bleiben bei der Auflösung der add/add-Konflikte in
  `CHANGELOG.md` und `llms.txt` erhalten.
- Beide geheimnistragenden Windows-Writer brechen jetzt geschlossen ab, wenn `icacls` die
  ausschließlich dem Eigentümer gewährte ACL nicht setzen kann, und entfernen ihre temporäre
  Datei bei ACL- oder atomaren Ersetzungsfehlern.
- Nur vorübergehende `PermissionError`-Statuslesefehler werden wiederholt, während der Windows-
  Supervisor seinen Laufzeitstatus atomar ersetzt; fehlerhaftes JSON und alle anderen Lesefehler
  brechen weiterhin geschlossen ab.

### Geprüft

- Der integrierte Baum von PR #2 besteht unter Windows 181 Tests und 2 Subtests; Ruff und
  `compileall` sind ohne Befund.

## Unveröffentlicht — 2026-08-30

### Geprüft

- Ein zweiter, unabhängiger Fresh-Install-Host, `<FRESH-HOST>`, erreichte dasselbe Ergebnis:
  Eingangs-Worktrees `open-ocean@243a703c` (Tag `ocean-full-laptop-hafenlicht-20260829`) und
  `ellmos-development-system@1b461c9c`, beide detached und sauber; Suite vor der Installation
  pytest 137/137, unittest 125/125, ruff ohne Befunde, `compileall` Exit 0.
- Der Plan vor dem Apply meldete 28/28 Bundles, 80/80 Skills, aber nur 51/65 Module
  (`full_composition: false`) — drei Pflicht-Provider waren noch nicht lokal vorhanden. Der Apply
  holte `automation-registry@ad40de721615518e409b53b00ed4b2a49840db28` und
  `automation-runtime@c2de7188626510b181c4ecf2708c15f2395e32aa` (beide aus
  `dev-bricks/automation-master.git`) sowie
  `software-endpoint-registry@ec50c92319ba8fc262d695b86818fc85666feff7` (aus
  `ellmos-ai/system-explorer`) als saubere, detached Checkouts.
- Nach dem Apply: 28/28 Bundles, 54/65 Module, 80/80 Skills, keine fehlende Pflichtkomponente,
  `full_composition: true`, unter `http://127.0.0.1:8810/control/`.
- Ein vollständiger `down`/`start`-Lebenszyklus bestand (gestoppt, Port frei, keine verwaisten
  Prozesse, danach erneut laufend ohne Zustandswiederverwendung), gefolgt von denselben
  HTTP-/Browser-/Prozessidentitätsprüfungen.
- Der verborgene Logon-Task mit eingeschränkten Benutzerrechten `EllmosOceanFullUserStart`
  startete den gepinnten Checkout bei der Bedarfsabnahme: `LastTaskResult 267009`
  (`SCHED_S_TASK_RUNNING` — der erwartete Code für einen absichtlich dauerhaft laufenden
  Serverprozess, nicht `0`), genau ein Supervisor und ein Kind unter
  `pythonw.exe`, wobei das Kind der einzige Listener auf `8810` ist; `full_composition: true`
  blieb danach bestätigt. Ein physischer Neustart wurde nicht getestet.
- Auf diesem Host lief kein BACH-Session-Sidecar (`service.running: false`, `pid: null`), daher
  wurde keiner gestoppt; BACH-Code, -Datenbanken, -Tasks und -Konfiguration sind unverändert.
- Auf diesem Host wurde kein Benutzer angelegt — eine bewusste Entscheidung (geräteseitige
  OS-Konto-Kopplung statt eines zusätzlichen App-Passworts), keine Installationslücke.

## Unveröffentlicht — 2026-08-29

### Hinzugefügt

- Gekoppelte englische/deutsche Produkt- und Stackgrenzen-Dokumente, abgesichert durch
  Dokumentvertragstests (am 2026-09-27 ins private Rezept-Repository verschoben).
- Wurzel-CLI `ocean.py` mit `plan`, `up`, `start`, `status`, `down` und `user add`.
- Fähigkeitsgesteuerte Auswahl genau eines aufgelösten `runtime.host`.
- Lokaler authentifizierter Runtime-Supervisor und Kompatibilitätsprojektionen für den
  ausgewählten Host.
- Passwortsichere delegierte Benutzeranlage; Passwörter erscheinen nicht in Prozessargumenten.
- Aufgelöste Komponentenmetadaten in Transaktionsberichten für Lebenszyklus-Konsumenten.
- Exakte, inhaltsgehashte Full-Dev-Komponentenbindungen für Integrationen zwischen Rezept und
  Anbieter; die erste Bindung ordnet `module:software-endpoint-registry` dem `system-explorer` am
  Commit `ec50c92319ba8fc262d695b86818fc85666feff7` zu.
- Die zweite exakte Bindung ordnet `module:automation-registry` dem `automation-master` am Commit
  `ad40de721615518e409b53b00ed4b2a49840db28` zu und verlangt `automation.registry`.
- Die dritte exakte Bindung ordnet die getrennte logische Rolle `module:automation-runtime` einer
  eigenen `automation-master`-Platzierung am Commit
  `c2de7188626510b181c4ecf2708c15f2395e32aa` zu und verlangt Runtime-Beobachtung,
  unveränderliche Belege und begrenzte Statistiken.
- Anbieterprüfung über Repository-Ursprung, exakten Git-HEAD, sauberen Checkout,
  Modulmanifest-Identität und deklarierte Fähigkeit, bevor eine gebundene Komponente als
  aufgelöst gelten kann.
- Fähigkeitsgesteuerter OCEAN-Produkteinstieg: Ein aufgelöster `unified-gui.host` wird unter
  `/control/` eingehängt, erhält den Bereitstellungstitel `OCEAN Full Dev` und läuft standardmäßig
  auf dem eigenen Port `8810` statt auf dem eigenständigen TerminPilot-PWA-Ursprung des
  Laufzeitanbieters.
- OCEAN-eigener Ursprungsadapter für Root-Umleitung, Produktmanifest und -Offline-Identität,
  Entfernung alter Service-Worker/Caches sowie Delegation der Anbieter-API.

### Behoben

- Die veraltete Gleichsetzung `ocean-full / open-ocean` wurde aus der aktuellen Produktsprache
  entfernt und im lebenden Plan als überholt markiert: open-ocean ist der öffentliche Teil, nicht
  die ganze Entwicklungskomposition.
- Der Reload-Prozess des Runtime-Hosts ist abgeschaltet; jeder Start erhält einen eigenen lokalen
  Secret-Key, damit ein authentifizierter Stopp keinen Reload-Kindprozess zurücklässt.
- Ein veralteter Stopp-Status der vorherigen Instanz löst beim Neustart keinen Fehlalarm mehr aus.
- Ein installierter Snapshot lässt sich nach dem Verschwinden von Supervisor und Kindprozess aus
  einem veralteten `running`-Status wiederherstellen, ohne eine veränderte Live-Rezeptautorität neu
  anzuwenden; belegte alte oder angeforderte Ports stoppen weiterhin sicher.
- Die falsche Produktadresse am Anbieter-Wurzelpfad wurde durch die aufgelöste
  OCEAN-Operator-Oberfläche ersetzt. Die frühere HTTP-200-Prüfung hatte TerminPilots
  Fachoberfläche akzeptiert, ohne die Produktidentität zu prüfen.
- Die Wurzel-CLI erzwingt UTF-8-Ausgabe, damit deutsche Hilfetexte unter Windows echte Umlaute
  behalten.
- Runtime-Importe schreiben kein Python-Bytecode mehr in externe Modulprojektionen.
- Vorhandene Rollback-Protokolleinträge bleiben über spätere Komponentendurchläufe erhalten;
  fehlerhafte, doppelte oder widersprüchliche Einträge stoppen die Transaktion vor Schreibzugriffen.
- Die Vorprüfung auf eine aktive Laufzeit und einen belegten Zielport liegt jetzt vor der
  Apply-Transaktion. Ein zweites `up --apply` kann nichts mehr holen oder aktivieren, bevor es die
  bereits laufende Sandbox meldet.
- Das verbleibende PWA-Identitätsleck auf Port `8810` ist geschlossen: Der Anbieter hatte am neuen
  OCEAN-Ursprung weiterhin eigenen Root, Manifest und root-weiten Worker ausgeliefert. Die
  Porttrennung allein war daher noch keine vollständige Produktgrenze.
- Vorübergehende Windows-Kollisionen beim atomaren Ersetzen der Supervisor-Statusdatei werden
  begrenzt wiederholt. Ein erfolgreicher Stopp hinterlässt jetzt `stopped`, keine temporäre
  Statusdatei, keinen Prozess und keinen Listener.

### Geprüft

- 137 Tests sind grün, einschließlich echter HTTP-Akzeptanz für Start, Status, Benutzeranlage,
  Stopp, Neustart, Wiederherstellung veralteter Zustände, Auswahl von Produktoberfläche und
  -ursprung, PWA-Bereinigung sowie schreibfreier Ablehnung einer bereits laufenden Sandbox.
- Der aktuelle private Full-Dev-Integrationskandidat bestätigt 28/28 OCEAN-Familien-Bundle-Pins,
  löst 54 von 65 Modulreferenzen und alle 80 Skills auf und ist unter
  `http://127.0.0.1:8810/control/` gesund.
- Der echte Anbieter für `software-endpoint-registry` wurde am exakten Pin geholt, projizierte zwei
  Software-Endpunkte (CLI und HTTP) und ergänzte einen Rollback-Protokolleintrag, ohne die 62
  vorhandenen Skill-Einträge zu verlieren.
- Der echte Anbieter für `automation-registry` ist ein sauberer abgetrennter Checkout am exakten
  `automation-master`-Pin und -Ursprung; sein Modulmanifest deklariert `automation.registry`.
- Der echte Anbieter für `automation-runtime` liegt als getrennte, saubere Platzierung am exakten
  `automation-master`-Pin und -Ursprung vor. Die Abnahme am installierten Anbieter bestätigte
  natives Provider- und Scheduler-Rücklesen, einen unveränderlichen inhaltsgehashten Beleg,
  begrenzte Statistiken und die Nichtausgabe roher Provider-/Scheduler-Inhalte.
- Das Therapy-Bundle ergänzt 18 aufgelöste und installierte Skills. Das erhaltende Protokoll
  umfasst jetzt 80 Skill-Einträge und drei Einträge gebundener Module.
- Die echte private Laufzeit legte einen zufälligen Wegwerfadministrator an, bestätigte dessen
  Passwort-Hash und kehrte nach der Bereinigung zum ursprünglichen Null-Benutzer-Stand zurück.
- Elf optionale Modulreferenzen bleiben unaufgelöst. Keine Pflichtkomponente fehlt; deshalb meldet
  die angewandte 28-Bundle-Entwicklungskomposition `full_composition: true`. Das ist weder ein
  öffentlicher Release- noch ein BACH-Paritäts- oder Fremdrechner-Vollsystemclaim.
- Der Full-Ocean-Auswahlcommit `1b461c9cb900ada15b8e104f2586a6b4a1ea5278` ist in den kanonischen
  Rezept-Branch `main` übernommen; dessen Nachlesestand lautet
  `b13f1b11626141d6dc6927028dc10008bc406866`.
- Ein frischer lokaler Blue-Green-Apply nach `<workspace>` erhielt den vorherigen
  Workspace als Rücksprungpunkt, holte alle drei exakten Anbieterpins, erreichte
  `full_composition: true` und bestand nach der Windows-Statusdatei-Reparatur einen echten
  Stopp-/Start-/Stopp-/Start-Zyklus.
- Ein kontrollierter Stopp-/Apply-/Start-Abgleich behielt die gesunde OCEAN-Identität bei: Root
  liefert `307` auf `/control/`, das UTF-8-Manifest heißt `OCEAN Full Dev`, und kein
  TerminPilot-Produktmarker erscheint.
- Der installierte Snapshot wurde unter `http://127.0.0.1:8810/control/` neu gestartet. HTTP und
  ein echter Playwright-Browser zeigten `OCEAN Full Dev`, keine TerminPilot-/
  Terminkoordination-Marker und ein navigierbares Skills-Panel; Port `8800` lauschte nicht mehr.
- In einem persistenten Playwright-Profil wurde der absichtlich angelegte alte Anbieter-Cache
  entfernt, während ein unabhängiger synthetischer künftiger OCEAN-Cache erhalten blieb;
  Service-Worker-Registrierungen lagen bei null, `/` leitete auf die OCEAN-Übersicht um, und der
  UTF-8-Titel behielt Gedankenstrich und deutsches `Ü` ohne Ersatzzeichen.
- Der verborgene Logon-Task mit eingeschränkten Benutzerrechten
  `EllmosOceanFullUserStart` startete den gepinnten Laufzeit-Checkout bei der Bedarfsabnahme mit
  Task-Ergebnis `0`, genau einem Supervisor-/Kind-/Listener-Tupel und gesundem Full-Ocean-Status.
  `StartWhenAvailable` ist bewusst aus, damit die Registrierung nicht mit einem manuellen Beleglauf
  kollidiert. Das bestätigt den Task-Pfad, aber keinen physischen Neustart.
- BACHs früherer Session-Sidecar wurde nach der OCEAN- und Logon-Task-Abnahme sauber über seine
  native CLI beendet. Die operative Task-Race-Lektion liegt als USMC-Lektion `62` vor.

Ein Integrations-Checkpoint-Tag ist kein öffentliches Release. Dieser Eintrag enthält weder eine
Sichtbarkeitsänderung noch eine Änderung an `PRIVATE.txt`.

## [0.1.2] - 2026-09-12

### Geändert
- **CI-Matrix und Workflow-Härtung**: pip-Caching (`cache: 'pip'`) für `actions/setup-python@v5` ergänzt und `timeout-minutes: 15` als Ausreißerschutz für die Test-Jobs in `.github/workflows/ci.yml` gesetzt.
- **Automatisierte Lifecycle-Workflows**: Den ökosystemweiten Standard-Workflow für veraltete Issues und PRs in `.github/workflows/stale.yml` ausgerollt.
- **Packaging- und Testabhängigkeiten**: `[project.optional-dependencies]` mit den Testabhängigkeiten (`pytest`, `ruff`) in `pyproject.toml` ergänzt und die Version auf `0.1.2` angehoben.
- **Multi-Host-Gitignore-Absicherung**: `.gitignore` gegen Multi-Host-Sync-Konflikte (`*-WORKSTATION*`, `*-ASUS-*`, `* (kopie)*`, `* (copy)*`, `*-conflict-*`, `*.sync-temp-*`), Multi-Agenten-Locks (`LOCK`, `LOCK.*`, `*.lock`, `LOCK.permissions.json`) und Wheel-Packaging-Artefakte (`wheelhouse/`, `.wheel-smoke/`) gehärtet.
- **Statusabgleich des Publikationsgatters**: Die formale Aufhebung des Publikationsgatters `PRIVATE.txt` gemäß Entscheidung D-20260909-003 und Nutzeranweisung in `README.md`, `README_de.md` und `llms.txt` dokumentiert.
- **Vertrags- und Metadatentests**: `tests/test_metadata.py` um Tests für die Integrität des Stale-Workflows, das pip-Caching, die optionalen Testabhängigkeiten und die Multi-Host-Gitignore-Muster erweitert; die Testzahlen der Suite abgeglichen (113 bestandene Tests).

## [0.1.1] - 2026-09-09

### Hinzugefügt
- **Zweisprachige README-Architektur und Auffindbarkeit**: Vollständige Struktur- und Ankerparität zwischen `README.md` und `README_de.md`, integrierte 14-Punkte-Schnellnavigation, moderne Shields.io-Badges und angereicherte Dokumentation.
- **Zwei Mermaid-Diagramme**: Interaktives Systemarchitektur-Flussdiagramm (`flowchart TD`) und ein Ende-zu-Ende-Diagramm des Lebenszyklus aus Paketauflösung, Verifikation, Staging und transaktionalem Rollback (`sequenceDiagram` mit Autonummerierung) in beiden Sprachfassungen.
- **Matrix der Governance- und Laufzeit-Invarianten**: 10 zentrale Architektur-Invarianten (`INV-LOCAL-01` bis `INV-SLA-10`), die Offline-Garantien, Fail-Closed-Verifikation, transaktionale Rollbacks, sandkasten-isolierte Aktivierungen, Nicht-Privilegierung und SLA-Grenzen beschreiben.
- **Geschwister-Ökosystem und Partner-Repositories**: Querverweise auf 16+ Partner-Repositories in `ellmos-ai`, `dev-bricks`, `file-bricks`, `doc-bricks`, `entertain-and-more` und `open-bricks`.
- **Härtung der Sicherheitsrichtlinie (`SECURITY.md`)**: `security@open-bricks.org` und eine verbindliche Triage-Zusage von 5 Werktagen in beiden Sprachabschnitten ergänzt.
- **Inventar der Drittlizenzen (`THIRD_PARTY_LICENSES.md`)**: Die Invariante „keine externen Laufzeitabhängigkeiten" und die permissive Lizenzierung der Entwicklungswerkzeuge dokumentiert.
- **Lokales Marketing-Log (`MARKETING-LOG.txt`)**: Stand der Auffindbarkeit, SEO-Schlüsselwörter und die Strategie für Verzeichniseinträge nach der Schleuse dokumentiert.
- **Automatisierte Vertragstests (`tests/test_metadata.py`)**: Testsuite erweitert; sie prüft die 14 Navigationsanker, die Mermaid-Syntax, die Vollständigkeit der Invarianten und die Lizenzen.
- **Synchronisierung des LLM-Kontexts (`llms.txt`)**: Version auf 0.1.1 angehoben und Zeitstempel auf 2026-09-09 aktualisiert.

## [0.1.0] - 2026-09-08

### Hinzugefügt

- **GitHub-Actions-CI-Workflow**: Multi-OS- (`ubuntu-latest`, `windows-latest`, `macos-latest`) und Multi-Version-Python-Matrix (`3.10`, `3.11`, `3.12`, `3.13`) in `.github/workflows/ci.yml` mit Nebenläufigkeitssteuerung (`cancel-in-progress: true`), ruff-Linting, Bytecode-Kompilierungsprüfung und pytest-Ausführung.
- **PEP-621-Standard-Packaging und -Metadaten (`pyproject.toml`)**: Projektmetadaten standardisiert mit Klassifikatoren (Python 3.10-3.13, OS Independent, Linux, Windows, macOS), pytest-Konfiguration (`pythonpath = ["."]`), ruff-Konfiguration und vollständigen Ökosystem-URLs (`Homepage`, `Repository`, `Issues`, `Changelog`, `Documentation`, `Security`, `Parent Organization`, `Umbrella Ecosystem`).
- **Zweisprachige Sicherheitsrichtlinie (`SECURITY.md`)**: Ausführliche Sicherheits- und Datenschutz-Invarianten zu Local-First und Zero-Egress, Fail-Closed-Verifikation und transaktionalem Rollback, verpflichtendem Dry-Run-First-Sicherheitsgatter, sandkasten-isolierter Aktivierung und Nicht-Privilegierung; enthält die Tabelle der unterstützten Versionen (`0.1.x`), eine Antwort-SLA von 48 Stunden und die offiziellen Meldewege für Sicherheitsfragen.
- **Automatisierte Metadaten- und Vertragstestsuite (`tests/test_metadata.py`)**: 7 neue Vertragstests, die die Integrität des CI-Workflows, die PEP-621-Metadatenangaben, die Invarianten der zweisprachigen Sicherheitsrichtlinie, README-Badges und Dokumentationsparität, die Synchronisierung von `llms.txt`, die `.gitignore`-Hygiene und die Offline-/Zero-Egress-Invarianten prüfen.
- **Maschinenlesbarer Projektkontext (`llms.txt`)**: Überblick über Architektur, Invarianten, Repository-Struktur und verifizierte Testsuiten.
- **Gitignore-Härtung**: `.gitignore` um Muster für Synchronisationskonflikte (`*.sync-conflict-*`, `*.conflict`, `*-CONFLIT-*`), Test-/Linter-Caches (`.ruff_cache/`, `.mypy_cache/`) und temporäre Sicherungsdateien erweitert.
- **README-Status und Shields.io-Badges**: Die ökosystemweiten Standard-Badges für CI-Status, Anzahl bestandener Tests, Python-Versionen, Plattformen, MIT-Lizenz, Sicherheitsrichtlinie, Datenschutz und Ökosystem-Links in `README.md` und `README_de.md` integriert.
