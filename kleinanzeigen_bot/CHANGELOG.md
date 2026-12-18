# Changelog

## 1.0.1

- Images werden auf GitHub vorgebaut, Home Assistant lädt sie nur noch herunter. Der lokale Build hat
  kleine Rechner (Raspberry Pi 4 mit 2 GB) überlastet und Home Assistant einfrieren lassen.
- Chromium im Sparmodus: ca. 330 MB statt 620 MB Arbeitsspeicher pro Anzeige.
- Neue Option `min_free_memory_mb` (Standard 400): Bei zu wenig freiem Speicher bricht der Job ab, statt
  Home Assistant auszubremsen. `/health` zeigt den freien Speicher.

## 1.0.0

- Erste Version: neue Anzeigen per API einstellen (`publish`, `draft`, `verify`), Preissuche auf
  kleinanzeigen.de, Browser-Desktop mit Captcha-Weiter-Knopf in der Seitenleiste.
- kleinanzeigen-bot Image `sha256:36965fba…` (Stand 2026-12-18).
