# Kleinanzeigen Bot

Stellt neue Anzeigen auf kleinanzeigen.de ein. Die Anzeigen kommen vom Claude-Skill
`kleinanzeigen-verkaufen` aus [sapkra/ha-kleinanzeigen](https://github.com/sapkra/ha-kleinanzeigen),
der sie über die API dieses Add-ons schickt. Einrichtung Schritt für Schritt: siehe dort. Im Add-on läuft der
Open-Source-Bot [kleinanzeigen-bot](https://github.com/Second-Hand-Friends/kleinanzeigen-bot)
in einem echten Chromium.

## Optionen

| Option | Bedeutung |
| --- | --- |
| Kleinanzeigen E-Mail / Passwort | Login. Das Passwort geht nur als Umgebungsvariable an den Bot und wird nie in eine Datei geschrieben. |
| Name, Postleitzahl, Telefon | Kontaktangaben jeder Anzeige. Telefon leer lassen, wenn sie nicht erscheinen soll. |
| Text unter jeder Beschreibung | Wird an jede Beschreibung angehängt, z. B. der Privatverkaufs-Hinweis. |
| API-Token | Schützt die API. Derselbe Wert steht in der `config.json` des Skills. |
| Mindestens freier Arbeitsspeicher | Ist beim Start einer Anzeige weniger frei (Standard 400 MB), bricht der Job ab, statt Home Assistant auszubremsen. 0 = aus. |

## Seitenleiste „Kleinanzeigen“

Zeigt den Browser des Bots und den Status der letzten Anzeige. Nur nötig, wenn der Bot auf dich wartet
(Captcha, SMS-Code, Login-Bestätigung): dort lösen, dann **Weiter (Captcha gelöst)** tippen.
Erreichbar nur über Home Assistant (auch per Home-Assistant-App am Handy).

## API (Port 8099, Bearer-Token)

`GET /health`, `GET /search?q=…`, `POST /ads`, `GET /jobs`, `GET /jobs/<id>`,
`POST /jobs/<id>/continue`, `POST /jobs/<id>/cancel`.
Von außen am besten über das Cloudflared-Add-on erreichbar machen, Ziel `http://<Hostname dieses Add-ons>:8099`.

## Arbeitsspeicher

Im Leerlauf ca. 50 MB. Während eine Anzeige eingestellt wird, läuft Chromium und braucht ca. 330 MB
zusätzlich, für 1 bis 2 Minuten. Auf einem Raspberry Pi mit 2 GB RAM geht das, wenn nicht schon alles
belegt ist.

## Daten

`/data/browser-profile` hält die Login-Cookies, `/data/jobs/<id>/` jede Anzeige mit Fotos und Bot-Log.

## Hinweise

- Automatisiertes Einstellen kann gegen die Nutzungsbedingungen von kleinanzeigen.de verstoßen.
  Nutzung auf eigenes Risiko.
- Privat sind 50 kostenlose Anzeigen pro 30 Tage möglich.
- Ändert Kleinanzeigen seine Seiten, braucht der Bot ein Update: im `Dockerfile` den Digest des Bot-Images
  erneuern und das Add-on neu bauen.

Seitenleiste, Captcha-Ablauf und Bot-Einstellungen sind dem Add-on
[Kleinanzeigen Bridge](https://github.com/skornehl/ha-addons) von Sebastian Kornehl (MIT) nachgebaut.
