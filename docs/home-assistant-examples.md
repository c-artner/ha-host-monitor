# Beispiele für Home Assistant

Die Entity-IDs entstehen aus `DEVICE_NAME` und dem Entity-Namen. In den Beispielen heißt das Gerät
`Linux Host`. Passe die IDs an deine Installation an (Einstellungen → Geräte & Dienste → Entitäten).

## Bestätigung vor Neustart und Herunterfahren

Tile-Karte mit Rückfrage, damit ein versehentlicher Tipp nichts auslöst:

```yaml
type: tile
entity: button.linux_host_neustart_in_1_min
name: Neustart
tap_action:
  action: perform-action
  perform_action: button.press
  target:
    entity_id: button.linux_host_neustart_in_1_min
  confirmation:
    text: Den Host in 1 Minute neu starten?
```

Dasselbe gilt für `button.linux_host_herunterfahren_in_1_min` und `button.linux_host_full_upgrade_starten`.

## Benachrichtigung, wenn Neustart oder Herunterfahren fehlschlägt

Der Sensor „Geplante Aktion“ zeigt bei einem Fehler einen Text, der mit `Fehler` beginnt:

```yaml
alias: Host Neustart fehlgeschlagen
triggers:
  - trigger: state
    entity_id: sensor.linux_host_geplante_aktion
actions:
  - if:
      - condition: template
        value_template: "{{ trigger.to_state.state.startswith('Fehler') }}"
    then:
      - action: persistent_notification.create
        data:
          title: Linux Host
          message: "Neustart oder Herunterfahren fehlgeschlagen: {{ trigger.to_state.state }}"
```

## Hinweis bei ausstehenden Docker-Updates

```yaml
alias: Docker-Image-Updates verfügbar
triggers:
  - trigger: numeric_state
    entity_id: sensor.linux_host_docker_image_updates_ausstehend
    above: 0
actions:
  - action: persistent_notification.create
    data:
      title: Linux Host
      message: >-
        Updates für {{ state_attr('sensor.linux_host_docker_image_updates_ausstehend', 'services') | join(', ') }}
        stehen bereit.
```

## Warnung bei knappem Arbeitsspeicher

```yaml
alias: Host Arbeitsspeicher knapp
triggers:
  - trigger: numeric_state
    entity_id: sensor.linux_host_ram_auslastung
    above: 90
    for: "00:05:00"
actions:
  - action: persistent_notification.create
    data:
      title: Linux Host
      message: "RAM-Auslastung seit 5 Minuten über 90 %."
```

## Systempakete nach Kategorie anzeigen

Markdown-Karte mit den Sicherheitsupdates und ihren Versionen (Attribut `packages` des Sensors):

```yaml
type: markdown
title: Sicherheitsupdates
content: >
  {% set pk = state_attr('sensor.linux_host_sicherheitsupdates', 'packages') or [] %}
  {% for p in pk %}- {{ p }}
  {% else %}Keine offenen Sicherheitsupdates.{% endfor %}
```

Benachrichtigung bei neuen Sicherheitsupdates:

```yaml
alias: Sicherheitsupdates verfügbar
triggers:
  - trigger: numeric_state
    entity_id: sensor.linux_host_sicherheitsupdates
    above: 0
actions:
  - action: persistent_notification.create
    data:
      title: Linux Host
      message: "{{ states('sensor.linux_host_sicherheitsupdates') }} Sicherheitsupdates verfügbar"
```
