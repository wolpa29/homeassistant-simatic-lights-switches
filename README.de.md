<img src="custom_components/simatic/brand/icon.png" align="right" width="64" height="64" alt="">

# PLC Control for S7

**Deutsch** · [English](README.md) · [Technische Referenz](docs/reference.md) · [Licht ausprobieren](docs/light-simulator.html) · [Rollo ausprobieren](docs/simulator.html)

Verbinde Home Assistant mit einer kompatiblen SPS der Reihe Siemens SIMATIC S7. Lege Lichter, Schalter, Taster und Rollos mit der vorhandenen SPS-Belegung an. Für ein Rollo reicht eine einzige Entität mit **Auf, Stopp und Ab**.

Dieses unabhängige Community-Projekt steht in keiner Verbindung zur Siemens AG. SIMATIC ist eine eingetragene Marke der Siemens AG und bezeichnet hier die kompatiblen Steuerungen.

**Sprache wechseln** unter [Benutzerprofil → Lokalisierung → Sprache](https://www.home-assistant.io/docs/configuration/user-configuration/). Nach dem Wechsel den Dialog neu öffnen. Deine Gerätenamen und SPS-Adressen bleiben gleich.

## Installation und Update auf 0.1.1

Du brauchst **Home Assistant Core ab 2025.11.0**. Sichere vor der Installation Home Assistant und die bisherige Komponente. Warte, bis alle Rollos stehen.

**Umstieg von 0.1.0?** Name, Icon und GitHub-Adresse haben sich geändert. Aktualisiere die bestehende Installation wie bisher. Einstellungen und Entitäts-IDs bleiben erhalten. Fehlt das Update in HACS, öffne dort das bisherige Repository und wähle **⋮ → Informationen aktualisieren**.

**Umstieg von 0.0.3?** Behalte die bestehende Integration. Gültige Einträge aus der Oberfläche behalten ihre Adressen und Entitäts-IDs. Ältere Verbindungen ohne gespeicherte Schreibmethode verwenden **Byte**. Wenn du eine lokale READ-ONLY-Version ersetzt, entfällt deren erzwungener Schreibschutz. Lies vor dem Update die [Hinweise zum Umstieg](docs/reference.md#upgrading-from-003).

<!-- ha-marketplace:exclude-start -->
[![Im Home Assistant Marketplace öffnen](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=wolpa29&repository=homeassistant-plc-control-for-s7&category=integration)
<!-- ha-marketplace:exclude-end -->

- **Marketplace** · Falls verfügbar, wähle dort **Installieren**. Du kannst auch unter **Einstellungen → Marketplace** [diesen GitHub-Link](https://github.com/wolpa29/homeassistant-plc-control-for-s7) hinzufügen. Wähle als Typ **Integration**.
- **HACS** · [Benutzerdefiniertes Repository öffnen](https://my.home-assistant.io/redirect/hacs_repository/?owner=wolpa29&repository=homeassistant-plc-control-for-s7&category=integration) oder `https://github.com/wolpa29/homeassistant-plc-control-for-s7` unter **HACS → ⋮ → Benutzerdefinierte Repositories** als **Integration** hinzufügen. Lade **PLC Control for S7** herunter oder aktualisiere die vorhandene Installation.
- **Manuell** · Entpacke den [Quellcode der Version 0.1.1](https://github.com/wolpa29/homeassistant-plc-control-for-s7/releases/tag/v0.1.1). Kopiere den Ordner `custom_components/simatic` ins Konfigurationsverzeichnis von Home Assistant und ersetze eine vorhandene Kopie vollständig.

**Starte Home Assistant anschließend neu.** Prüfe bei bestehenden Einträgen den Schreibzugriff und die Rückmeldungen. Neue Rollos und Taster legst du bei Bedarf selbst an. Deine Dashboards bleiben unverändert.

## Schnellstart

1. **Verbinden.** Öffne für eine neue SPS **Einstellungen → Geräte & Dienste → Integration hinzufügen → PLC Control for S7**. Übernimm IP-Adresse oder Hostname, Rack und Steckplatz aus der SPS-Konfiguration. Beginne mit **Nur lesen**. Dieser Modus sperrt auch Stopp.
2. **Gerät hinzufügen.** Wähle auf der Integrationsseite den Typ. Über das Zahnrad kannst du die Werte später ändern. Prüfe vor dem Aktivieren des Schreibzugriffs die Rückmeldung. **Byte** schreibt das ganze Steuerbyte, **Einzelbit** setzt SPS-Unterstützung voraus.

<details>
<summary><b>Welchen Gerätetyp und welche Adressen brauche ich?</b></summary>

| Was macht die SPS? | Was wähle ich? |
| --- | --- |
| Ein Tastimpuls schaltet um, ein zweites Bit meldet den Zustand. | Licht → **Ein Taster zum Umschalten** oder Schalter → **Zielzustand mit Rückmeldung** |
| Ein Tastimpuls schaltet ein, ein anderer aus. | Licht → **Getrennte Taster für Ein und Aus** |
| Ein Bit muss für „Ein“ gesetzt bleiben. | Licht oder Schalter → **Dauerbit für Ein und Aus** |
| Jeder Druck löst einen Befehl aus, etwa bei einer Klingel. | **Taster** ohne Zustandsanzeige |
| Ein bestehender Schalter muss bei „Ein“ und „Aus“ je einen Impuls senden. | **Tastimpuls bei Ein und Aus**. Auch „Aus“ kann einen Motor starten. Von Szenen und Sammelbefehlen ausschließen. |
| Der zweite Impuls in Fahrtrichtung stoppt den Motor. | **Rollo hinzufügen** |

**Adressen lesen.** Als Beispiel bedeutet `DB12.DBX3.5` Steuer-DB **12**, Byte **3**, Bit **5**. Die Impulsdauer in Millisekunden bestimmt, wie lange das Bit gesetzt bleibt. Die Rückmeldung kommt aus einem Datenbaustein (DB) oder dem Ausgangsbereich (PA). Bei `PA 7.2` sind Byte **7** und Bit **2** gemeint. Verwende stets die tatsächliche Belegung deiner SPS.

</details>

## Ein Licht einrichten

1. **Schaltart wählen.** Schaltet derselbe Taster ein und aus, wähle **Ein Taster zum Umschalten**. Hat die SPS dafür zwei Eingänge, wähle **Getrennte Taster für Ein und Aus**. Beide Varianten ergeben eine einzige Lichtentität.
2. **Steuerung eintragen.** Gib die Adresse des Tasters und die Impulsdauer an. Bei zwei Tastern kommt zuerst **Ein**, danach **Aus**. Die Impulsdauer gilt für beide.
3. **Zustand zuordnen.** Wähle das eigene Rückmeldebit der Lampe in DB oder PA. Ist der gewünschte Zustand schon erreicht, entfällt der Impuls. Auch ein Druck am Wandtaster wird über die Rückmeldung sichtbar.

[**Licht offline ausprobieren**](docs/light-simulator.html) · Klicke zweimal auf „Einschalten“ und beobachte den Impulszähler. Auf GitHub die HTML-Datei herunterladen und im Browser öffnen.

<details>
<summary><b>Bilder, Beispieladressen und erweiterte Rückmeldung</b></summary>

| Schaltart | Rückmeldung | Simulation |
| :---: | :---: | :---: |
| [![Schaltart wählen](docs/images/light-mode-de.png)](docs/images/light-mode-de.png) | [![Rückmeldung einstellen](docs/images/light-feedback-de.png)](docs/images/light-feedback-de.png) | [![Lichtdemo](docs/images/light-simulator-de.png)](docs/light-simulator.html) |

| Beispiel | Ein Taster | Getrennte Taster |
| --- | --- | --- |
| Einschalten | `DB12.DBX3.5` | `DB12.DBX3.5` |
| Ausschalten | derselbe Taster | `DB12.DBX3.6` |
| Rückmeldung | `DB12.DBX4.5` | `DB12.DBX4.5` |

- **Impulsdauer** legt fest, wie lange der Eingang aktiv ist. Für neue Lichter sind 10 ms voreingestellt. Übernimm den zur SPS passenden Wert.
- **Rückmeldung invertieren** aktivierst du nur bei 0 = Licht an. Die Steuerbits bleiben unverändert.
- **Bestätigungszeit** bestimmt, wie lange die Integration nach dem Befehl auf den Zustand wartet. Standard sind 2,5 s, einstellbar von 0,1 bis 30 s. Bei fehlender Bestätigung sendet sie keinen zweiten Impuls. Prüfe zuerst die Rückmeldung.

Für „Licht aus“ je Raum oder Etage ordne die einzelnen Lampen ihren [Bereichen und Etagen](https://www.home-assistant.io/docs/organizing/floors/) zu. Nutze in Home Assistant `light.turn_off`. Schließe reine Impulskanäle und frühere SPS-Sammeltaster aus diesen Zielen aus.

</details>

## Ein Rollo einrichten

Ein zweiter Impuls in Fahrtrichtung muss den Motor stoppen.

1. **Ansteuerung und Positionsquelle wählen.** „SPS-Adressen direkt eingeben“ erzeugt nur das Cover. Wenn du in dieser Integration schon zwei passende Schalter hast, kannst du sie samt bestehenden Entitäts-IDs behalten.
2. **Auf und Ab zuordnen.** Jede Richtung braucht ihren eigenen Befehl und ein eigenes Fahrmeldebit im selben PA-Byte. Wähle nur die Taster desselben Motors. Etagenbefehle lassen sich als Sammeltaster kennzeichnen.
3. **Optional die Position einrichten.** Ohne Positionsanzeige ist die Einrichtung nach Ab abgeschlossen. Mit Schätzung oder Sensor folgt eine vierte Seite.

| Positionsquelle | Wann ist sie sinnvoll? |
| --- | --- |
| **Keine Positionsanzeige** | Auf, Stopp und Ab reichen aus. |
| **Aus Fahrzeiten schätzen** | Du kennst die Höhe und die Fahrzeiten. Die Schätzung folgt auch beobachteten Fahrten am Wandtaster. |
| **Externer Sensor oder Zahlenhelfer** | Eine unabhängige Entität meldet die Position regelmäßig. |

**So sieht die Einrichtung aus.** Die Bilder aus Home Assistant 2026.12.2 zeigen ein Testrollo. Die letzte Seite hängt von deiner Auswahl ab. Klicke für die volle Größe auf ein Bild.

| Auswahl | Fahrzeiten | Externer Sensor |
| :---: | :---: | :---: |
| [![Positionsquelle auswählen](docs/images/blind-source-de.png)](docs/images/blind-source-de.png) | [![Fahrzeiten und Anlaufzeiten](docs/images/blind-timing-de.png)](docs/images/blind-timing-de.png) | [![Sensor, Endwerte und Zeitgrenzen](docs/images/blind-external-de.png)](docs/images/blind-external-de.png) |

<details>
<summary><b>Fahrzeiten und Verzögerungen richtig eintragen</b></summary>

| Feld | Bedeutung |
| --- | --- |
| Höhe | Freie Öffnung in Zentimetern, wenn das Rollo ganz oben ist. |
| Fahrzeit nach oben / unten | Miss den kompletten Weg je Richtung in Sekunden. Lass die Wartezeit vor der Bewegung weg. |
| Grundzeit bei jedem Start | Zeit von der aktiven SPS-Fahrmeldung bis zur Bewegung. Bei sofortigem Start 0 lassen. |
| Zusätzlich ab 0 % / 100 % | Nur die zusätzliche Wartezeit aus der jeweiligen Endlage. Beim Start in der Mitte zählt allein die Grundzeit. |

Beispiel mit 50 s zum Öffnen, 0,2 s Grundzeit und 0,5 s Zuschlag von unten. Von 0 auf 50 % ergeben sich 25,7 s. Von 25 auf 75 % sind es 25,2 s.

Eine vollständige beobachtete Fahrt liefert die erste Referenz. Alternativ setzt **Entwicklerwerkzeuge → Aktionen → Geschätzte Rollo-Position korrigieren** die sichtbare Öffnung bei Stillstand, ohne den Motor zu starten. Eine aktive Fahrmeldung beweist keine mechanische Bewegung.

</details>

<details>
<summary><b>Sensorwerte, Zeitgrenzen und umgekehrte Skala</b></summary>

Wähle einen numerischen Sensor oder Zahlenhelfer. Gib die realen Werte bei geschlossenem und offenem Rollo an. Die Umrechnung erfolgt linear. Misst die Quelle Prozent geschlossen, gib **100 bei geschlossen** und **0 bei offen** ein. Dann ergibt ein Wert von 20 eine Öffnung von 80 %. Bei Höhe 0 entfällt die Zentimeteranzeige.

- **Messwertalter** (10 s) sollte über dem normalen Meldeintervall liegen. Veraltete oder ungültige Werte machen die Position unbekannt und sperren neue Zielfahrten.
- **Frist ohne Fortschritt** (3 s) muss Motoranlauf und Sensorintervall abdecken. Ein unverändert gemeldeter Wert ist kein Fortschritt.
- **Maximale Fahrdauer** (90 s) muss für den gesamten Weg reichen. Beide Fahrfristen beginnen mit der bestätigten Fahrmeldung.

Die externe Quelle ersetzt die Schätzung. Nutze langsame oder manuell gepflegte Helfer nur für die Anzeige. Eine fehlende Meldung oder Zeitüberschreitung während einer eigenen Zielfahrt führt zur Stoppprüfung.

</details>

## Öffnung ausprobieren

[**0 % = ganz unten · 100 % = ganz oben**](https://contributors.home-assistant.io/core/entities/cover/). Im [Offline-Simulator](docs/simulator.html) kannst du die Werte ändern und eine Fahrt in achtfacher Geschwindigkeit ansehen. Auf GitHub die HTML-Datei herunterladen und lokal im Browser öffnen. Die Demo sendet keine Befehle.

[![Simulation von 22 auf 74 Prozent Öffnung](docs/images/simulator-de.png)](docs/simulator.html)

**Zielpositionen anfahren** ist je Rollo separat aktivierbar. Prüfe zuerst die Zuordnung und den Stopp. Der [Positionsregler auf der Kachel](https://www.home-assistant.io/dashboards/features/#cover-position) gibt einen echten Fahrbefehl. Ein neues Ziel ersetzt das laufende Ziel. Bei einer Handfahrt zuerst stoppen und den Stillstand abwarten. Bei Ausfall der Verbindung oder von Home Assistant kann das Rollo bis zur Endlage weiterlaufen.

[Fehlerverhalten und technische Grenzen](docs/reference.md#connection-and-failure-behavior) · [Umstieg von 0.0.3](docs/reference.md#upgrading-from-003)

## Lizenz und Beiträge

Copyright © 2026 Paul Wolfmajer. Veröffentlicht unter der [GNU General Public License, ausschließlich Version 3](LICENSE), ohne Gewährleistung.

Wenn du die Integration verbesserst, teile deine Änderungen gerne in einem öffentlichen Fork oder als Pull Request. So profitieren auch andere davon. Ein Beitrag zu diesem Repository ist freiwillig.
