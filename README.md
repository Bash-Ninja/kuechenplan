# Küchenplan

Home-Assistant-Integration für den Essensalltag: Ein Assistent wie Claude plant über MCP, und
Kalender, Einkaufslisten, Sensoren und die Küchen-Ansicht folgen automatisch aus diesem einen Plan.

- **Tablet und Handy:** Eigener Eintrag in der Seitenleiste mit Woche, Kochmodus (Portionen, Timer,
  Bildschirm bleibt an), Einkauf und Kühlschrank.
- **Einkauf:** Eine To-do-Liste pro Laden, nach Gang sortiert. Jedes Produkt steht genau einmal darauf, egal
  wie viele Rezepte es brauchen, mit Wochentag und Gericht dahinter. Eigene Einträge wie „Zwiebeln“ werden mit
  dem Plan zusammengelegt. Der Vorrat wird abgezogen, Abgehaktes bleibt beim Neuplanen erhalten.
- **Frischekauf:** Frische Zutaten für Mahlzeiten nach dem Frischetag wandern auf diesen Tag und
  ziehen mit um, wenn Tage getauscht werden. Braucht ein Produkt beides, bleibt es eine Zeile mit dem
  Hinweis, wie viel erst am Frischetag dazukommt.
- **Spontan kochen:** Rezept antippen, Fehlendes landet sofort auf der Einkaufsliste, danach direkt in den
  Kochmodus. Der Wochenplan bleibt unberührt, gekocht wird trotzdem für künftige Pläne gemerkt.
- **Was kann ich kochen?** Rezepte nach dem sortiert, was da ist und was bald abläuft, in der App und über
  das Tool `what_can_i_cook`, mit dem Claude auch neue Gerichte aus dem Vorrat vorschlagen kann.
- **Weiterkochen:** Schritt, Portionen und Timer liegen auf dem Server. Wer die App schließt, landet beim
  Öffnen wieder an derselben Stelle, auch auf einem anderen Gerät.
- **Kochschritte mit Mengen:** Jeder Schritt zeigt, was jetzt in den Topf kommt und welches Gerät auf welche
  Stufe muss. Mengen im Text rechnen sich mit den Portionen um und werden auf Küchenmaße gerundet
  (1½ Zwiebeln ja, 1⅓ Eier nein).
- **Küchengeräte:** In der App unter Rezepte eintragen, mit Hinweisen wie „Induktion, Stufen 1–9“. Claude plant
  nur mit dem, was da ist, und wird gewarnt, wenn ein Rezept ein fehlendes Gerät braucht.
- **Packungen und Reste:** Mit bekannter Packungsgröße sagt die Liste „2 × 400 g, 150 g bleiben für später“.
  Gekauftes bleibt den Gerichten zugeordnet, für die es gekauft wurde, der Rest der Packung landet beim Abhaken
  im Vorrat. Kochen verbraucht zuerst das Gekaufte, dann den Vorrat; Gerichte, die niemand als gekocht markiert,
  werden nach ihrem Tag abgezogen. Der nächste Plan verbraucht die Reste zuerst. Mit Preisen pro Packung zeigt
  die Liste eine Schätzung pro Laden.
- **Rezepte:** Bewertung und Kommentare jedes Kochens im Rezept, „Lieblinge“ als Filter, Löschen in der App
  oder per `delete_recipe`. Mengen stehen so, wie man kocht: ½ Zucchini, 1 Zwiebel, 2 EL Öl. Unpassende
  Einheiten wie Mehl in ml, Milch in g oder Zucchini in g werden beim Speichern abgelehnt.
- **Inventur:** Geführte Zählung in der App, oder per Chat und Foto über Claude. Was bald abläuft,
  bekommt der Planer zuerst genannt.

Alles liegt im Klartext in `.storage/kuechenplan`, also auch in HA-Backups.

## Einrichtung

Benötigt Home Assistant 2026.10 oder neuer.

1. `custom_components/kuechenplan` nach `/config/custom_components/` kopieren oder über HACS als
   benutzerdefiniertes Repository installieren, dann HA neu starten.
2. Integration „Küchenplan“ hinzufügen: Läden, Kochtage, Frischetag und Inventur-Abstand angeben.
3. In der Integration „Model Context Protocol Server“ zusätzlich die API „Küchenplan“ auswählen.
   Der Connector unter `<externe HA-URL>/api/mcp` bietet dann die Tools an.

## MCP-Tools

| Zweck | Tools |
|---|---|
| Lesen | `get_planning_context`, `get_plan`, `get_recipe`, `search_recipes`, `get_shopping_list`, `get_inventory`, `what_can_i_cook` |
| Planen | `apply_week_plan`, `set_day`, `clear_day`, `swap_days`, `mark_cooked`, `upsert_recipe`, `delete_recipe`, `set_preferences`, `set_appliances` |
| Spontan | `add_adhoc_meal`, `remove_adhoc_meal`, `mark_adhoc_cooked` |
| Einkauf | `add_shopping_items`, `set_shopping_item_done`, `remove_shopping_items`, `set_store_sections` |
| Vorrat | `update_inventory`, `record_inventory_audit` |

Alle Tools gibt es auch als Dienste `kuechenplan.<tool>`, zum Beispiel für Automationen oder ha-mcp.

## Für Automationen

- `sensor.kuchenplan_heute`, `sensor.kuchenplan_morgen`: Gericht mit Kochzeit, Details als Attribute
- `sensor.kuchenplan_frischekauf_offen`, `sensor.kuchenplan_lauft_bald_ab`: Anzahl mit Liste als Attribut
- `binary_sensor.kuchenplan_plan_fehlt`, `binary_sensor.kuchenplan_reistag`,
  `binary_sensor.kuchenplan_inventur_fallig`
- `calendar.kuchenplan_essensplan`, `todo.kuchenplan_einkauf_<laden>`
- Ereignisse `kuechenplan_plan_applied`, `kuechenplan_meal_cooked` und `kuechenplan_timer_finished`
  (der Timer ist abgelaufen, gut für eine Push-Nachricht, wenn die App zu ist)
- Direktlinks für Push-Nachrichten: `/kuechenplan?view=einkauf&store=rewe`, `view=kuehlschrank`, `view=kochen`

## Tests

```bash
python3 -m venv .venv
.venv/bin/pip install uv
VIRTUAL_ENV=.venv .venv/bin/uv pip install homeassistant==2026.10.4 pytest-homeassistant-custom-component \
  mcp==1.28.1 aiohttp_sse==2.2.0 anyio==4.14.2 home-assistant-frontend==20260930.5 Pillow \
  gazetteer-matcher hassil home-assistant-intents
.venv/bin/python -m pytest
```

## Lizenzen

Die Schriften in `frontend/fonts` (Bricolage Grotesque, Instrument Sans) stehen unter der SIL Open Font License 1.1.
