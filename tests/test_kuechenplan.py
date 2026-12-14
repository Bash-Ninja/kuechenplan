"""End-to-end tests through the real Home Assistant MCP server."""

import json

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.kuechenplan.const import (
    CONF_AUDIT_INTERVAL,
    CONF_FRESH_WEEKDAY,
    CONF_PLAN_WEEKDAYS,
    CONF_STORES,
    DOMAIN,
    EVENT_PLAN_APPLIED,
    EVENT_TIMER_FINISHED,
)

CLIENT_ID = "https://claude.example/"
SUNDAY = "2026-11-01 10:00:00+01:00"
MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY = (
    "2026-11-02",
    "2026-11-03",
    "2026-11-04",
    "2026-11-05",
    "2026-11-06",
)
PAD_KRA_PAO = {
    "name": "Pad Kra Pao",
    "servings": 2,
    "minutes": 20,
    "rice": True,
    "ingredients": [
        {"name": "Hackfleisch", "amount": 300, "unit": "g", "store": "rewe", "section": "Fleisch und Fisch"},
        {"name": "Thai-Basilikum", "amount": 1, "unit": "Bund", "store": "rewe", "section": "Obst und Gemüse", "fresh": True},
        {"name": "Eier", "amount": 2, "unit": "Stk.", "store": "rewe", "section": "Kühlregal"},
        {"name": "Sojasauce", "amount": 3, "unit": "EL", "staple": True},
    ],
    "steps": [{"text": "Anbraten", "minutes": 5}, {"text": "Servieren"}],
}
LACHS = {
    "name": "Lachs",
    "servings": 2,
    "minutes": 30,
    "ingredients": [
        {"name": "Lachsfilet", "amount": 0.3, "unit": "kg", "store": "REWE", "section": "Fleisch und Fisch", "fresh": True},
        {"name": "Eier", "amount": 2, "unit": "Stück", "store": "rewe", "section": "Kühlregal"},
        {"name": "Paprika", "amount": 3, "unit": "Stk.", "store": "rewe", "section": "Obst und Gemüse"},
    ],
    "steps": [{"text": "Braten"}],
}


class Client:
    """Minimal MCP client."""

    def __init__(self, http, token: str) -> None:
        """Initialize the client."""
        self._http = http
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

    async def tools(self) -> dict:
        """Return the offered tools by name."""
        response = await self._http.post(
            "/api/mcp",
            headers=self._headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status == 200
        data = await response.json()
        return {tool["name"]: tool for tool in data["result"]["tools"]}

    async def call(self, name: str, /, **arguments) -> dict:
        """Call a tool that should succeed."""
        failed, result = await self.call_raw(name, **arguments)
        assert not failed, result
        return result

    async def call_raw(self, name: str, /, **arguments) -> tuple[bool, dict | str]:
        """Call a tool, returning whether it failed and its result."""
        response = await self._http.post(
            "/api/mcp",
            headers=self._headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        data = await response.json()
        result = data["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            return True, text
        return False, json.loads(text)


@pytest.fixture
async def mcp(hass: HomeAssistant, hass_client_no_auth, hass_admin_user, freezer) -> Client:
    """Set up the integration and the real MCP server."""
    freezer.move_to(SUNDAY)
    await hass.config.async_set_time_zone("Europe/Berlin")
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "http", {})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_STORES: "REWE, Lidl",
            CONF_PLAN_WEEKDAYS: ["0", "1", "2", "3", "4"],
            CONF_FRESH_WEEKDAY: "2",
            CONF_AUDIT_INTERVAL: 14,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    entry = MockConfigEntry(domain="mcp_server", data={"llm_hass_api": [DOMAIN]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    refresh = await hass.auth.async_create_refresh_token(hass_admin_user, CLIENT_ID)
    token = hass.auth.async_create_access_token(refresh)
    return Client(await hass_client_no_auth(), token)


def by_name(items: list[dict]) -> dict[str, dict]:
    """Index shopping items by name, requiring them to be unique."""
    result = {item["name"]: item for item in items}
    assert len(result) == len(items)
    return result


async def test_tools_have_usable_schemas(mcp: Client) -> None:
    """A planner sees nested recipes in the tool schema."""
    tools = await mcp.tools()
    assert "get_planning_context" in tools
    days = tools["apply_week_plan"]["inputSchema"]["properties"]["days"]
    recipe = days["items"]["properties"]["recipe"]["properties"]
    assert "ingredients" in recipe
    assert "fresh" in recipe["ingredients"]["items"]["properties"]


async def test_plan_fills_calendar_lists_and_sensors(
    hass: HomeAssistant, mcp: Client
) -> None:
    """Everything visible follows from a single plan call."""
    events = async_capture_events(hass, EVENT_PLAN_APPLIED)
    assert hass.states.get("binary_sensor.kuchenplan_plan_fehlt").state == "on"

    result = await mcp.call(
        "apply_week_plan",
        days=[
            {"date": MONDAY, "recipe": PAD_KRA_PAO},
            {"date": THURSDAY, "recipe": LACHS, "offers": [
                {"item": "Paprika", "store": "lidl", "label": "-25 %"}
            ]},
        ],
    )
    await hass.async_block_till_done()
    assert result["planned_days"] == [MONDAY, THURSDAY]
    assert result["shopping"] == {"rewe": 4, "lidl": 1}
    assert hass.states.get("binary_sensor.kuchenplan_plan_fehlt").state == "off"
    assert hass.states.get("todo.kuchenplan_einkauf_rewe").state == "4"
    assert hass.states.get("todo.kuchenplan_einkauf_lidl").state == "1"
    assert len(events) == 1

    rewe = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert rewe["Eier"]["amount"] == "4 Stk."  # Stück and Stk. add up
    assert rewe["Lachsfilet"]["amount"] == "300 g"  # kg is converted
    assert rewe["Lachsfilet"]["buy_on"] == WEDNESDAY
    assert rewe["Thai-Basilikum"]["buy_on"] is None  # Monday is before the trip
    assert "Sojasauce" not in rewe  # Staples stay out
    lidl = by_name((await mcp.call("get_shopping_list", store="lidl"))["items"])
    assert lidl["Paprika"]["offer"] == "-25 %"

    response = await hass.services.async_call(
        "calendar",
        "get_events",
        {"start_date_time": "2026-11-01 00:00:00", "duration": {"days": 7}},
        target={"entity_id": "calendar.kuchenplan_essensplan"},
        blocking=True,
        return_response=True,
    )
    summaries = [
        event["summary"]
        for event in response["calendar.kuchenplan_essensplan"]["events"]
    ]
    assert summaries == ["Pad Kra Pao (20 Min.)", "Lachs (30 Min.)"]
    assert hass.states.get("sensor.kuchenplan_morgen").state == "Pad Kra Pao (20 Min.)"
    assert hass.states.get("sensor.kuchenplan_morgen").attributes["rice"] is True
    assert hass.states.get("sensor.kuchenplan_frischekauf_offen").state == "1"


async def test_replanning_is_idempotent_and_keeps_ticks(
    hass: HomeAssistant, mcp: Client
) -> None:
    """Repeating a plan changes nothing, removing a meal removes its needs."""
    days = [
        {"date": MONDAY, "recipe": PAD_KRA_PAO},
        {"date": THURSDAY, "recipe": LACHS},
    ]
    await mcp.call("apply_week_plan", days=days)
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    await mcp.call("set_shopping_item_done", id=items["Hackfleisch"]["id"])
    await mcp.call("add_shopping_items", items=[{"name": "Kaffee", "store": "rewe"}])

    await mcp.call("apply_week_plan", days=days)
    items = by_name(
        (await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"]
    )
    assert items["Hackfleisch"]["done"] is True
    assert items["Eier"]["amount"] == "4 Stk."
    assert "Kaffee" in items

    await mcp.call("apply_week_plan", days=[days[0]])
    items = by_name(
        (await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"]
    )
    assert "Lachsfilet" not in items
    assert items["Eier"]["amount"] == "2 Stk."
    assert "Kaffee" in items


async def test_more_needed_reopens_only_the_difference(mcp: Client) -> None:
    """Something ticked comes back with what is still missing."""
    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    await mcp.call("set_shopping_item_done", id=items["Eier"]["id"])

    await mcp.call("set_day", date=THURSDAY, recipe=LACHS)
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Eier"]["amount"] == "2 Stk."
    assert items["Eier"]["done"] is False


async def test_swap_moves_the_fresh_trip(mcp: Client) -> None:
    """A fresh ingredient follows its meal to another day."""
    await mcp.call("apply_week_plan", days=[{"date": THURSDAY, "recipe": LACHS}])
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Lachsfilet"]["buy_on"] == WEDNESDAY

    await mcp.call("swap_days", first=THURSDAY, second=MONDAY)
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Lachsfilet"]["buy_on"] is None
    plan = await mcp.call("get_plan")
    assert [day["date"] for day in plan["days"]] == [MONDAY]


async def test_inventory_reduces_the_list_and_cooking_uses_it(
    hass: HomeAssistant, mcp: Client
) -> None:
    """Stock is subtracted, cooking takes it out once."""
    await mcp.call(
        "update_inventory",
        items=[
            {"name": "Eier", "amount": 3, "unit": "Stück"},
            {"name": "Hackfleisch", "amount": 1, "unit": "kg", "location": "Tiefkühler"},
        ],
    )
    await mcp.call(
        "apply_week_plan",
        days=[
            {"date": MONDAY, "recipe": PAD_KRA_PAO},
            {"date": THURSDAY, "recipe": LACHS},
        ],
    )
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Eier"]["amount"] == "1 Stk."
    assert "Hackfleisch" not in items

    result = await mcp.call("mark_cooked", date=MONDAY, rating=3)
    assert "2 Stk. Eier" in result["taken_from_inventory"]
    again = await mcp.call("mark_cooked", date=MONDAY)
    assert again["taken_from_inventory"] == []

    inventory = by_name((await mcp.call("get_inventory"))["items"])
    assert inventory["Eier"]["amount"] == 1
    assert inventory["Hackfleisch"]["amount"] == 700


async def test_audit_replaces_a_location_and_clears_the_reminder(
    hass: HomeAssistant, mcp: Client
) -> None:
    """A count removes what is gone, only in the counted location."""
    assert hass.states.get("binary_sensor.kuchenplan_inventur_fallig").state == "on"
    await mcp.call(
        "update_inventory",
        items=[
            {"name": "Milch", "amount": 1, "unit": "l"},
            {"name": "Erbsen", "amount": 450, "unit": "g", "location": "Tiefkühler"},
        ],
    )
    result = await mcp.call(
        "record_inventory_audit",
        location="Kühlschrank",
        replace=True,
        items=[{"name": "Sahne", "amount": 200, "unit": "ml", "best_before": "2026-11-02"}],
    )
    await hass.async_block_till_done()
    assert result == {"counted": 2, "removed": 1}
    names = set(by_name((await mcp.call("get_inventory"))["items"]))
    assert names == {"Sahne", "Erbsen"}
    assert hass.states.get("binary_sensor.kuchenplan_inventur_fallig").state == "off"
    assert hass.states.get("sensor.kuchenplan_lauft_bald_ab").state == "1"

    context = await mcp.call("get_planning_context")
    assert context["expiring_soon"][0]["name"] == "Sahne"


async def test_failed_plan_changes_nothing(mcp: Client) -> None:
    """A broken day leaves the existing plan and recipes alone."""
    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    failed, error = await mcp.call_raw(
        "apply_week_plan",
        days=[
            {"date": TUESDAY, "recipe": LACHS},
            {"date": WEDNESDAY, "recipe_id": "gibt-es-nicht"},
        ],
    )
    assert failed
    assert "gibt-es-nicht" in error
    plan = await mcp.call("get_plan")
    assert [day["date"] for day in plan["days"]] == [MONDAY]
    assert (await mcp.call("search_recipes", query="Lachs"))["recipes"] == []


async def test_todo_entity_ticks_and_deletes(hass: HomeAssistant, mcp: Client) -> None:
    """The Home Assistant app works on the same lists."""
    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    await hass.services.async_call(
        "todo",
        "add_item",
        {"item": "Kaffee"},
        target={"entity_id": "todo.kuchenplan_einkauf_rewe"},
        blocking=True,
    )
    await hass.services.async_call(
        "todo",
        "update_item",
        {"item": "Eier (2 Stk.)", "status": "completed"},
        target={"entity_id": "todo.kuchenplan_einkauf_rewe"},
        blocking=True,
    )
    await hass.services.async_call(
        "todo",
        "remove_item",
        {"item": "Hackfleisch (300 g)"},
        target={"entity_id": "todo.kuchenplan_einkauf_rewe"},
        blocking=True,
    )
    items = by_name(
        (await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"]
    )
    assert items["Eier"]["done"] is True
    assert "Hackfleisch" not in items
    assert items["Kaffee"]["source"] == "manual"

    # Ticking an own entry with an amount keeps its name.
    await mcp.call("add_shopping_items", items=[{"name": "Milch", "amount": 1, "unit": "l"}])
    await hass.services.async_call(
        "todo",
        "update_item",
        {"item": "Milch (1 l)", "status": "completed"},
        target={"entity_id": "todo.kuchenplan_einkauf_rewe"},
        blocking=True,
    )
    items = by_name(
        (await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"]
    )
    assert items["Milch"]["done"] is True

    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    items = (await mcp.call("get_shopping_list", store="rewe"))["items"]
    assert "Hackfleisch" not in by_name(items)


async def test_data_survives_a_reload(hass: HomeAssistant, mcp: Client) -> None:
    """Plan and inventory are still there after a reload."""
    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kuchenplan_morgen").state == "Pad Kra Pao (20 Min.)"


async def test_services_and_websocket(
    hass: HomeAssistant, mcp: Client, hass_ws_client
) -> None:
    """Automations and the panel reach the same operations."""
    await hass.services.async_call(
        DOMAIN,
        "apply_week_plan",
        {"days": [{"date": MONDAY, "recipe": PAD_KRA_PAO}]},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get("todo.kuchenplan_einkauf_rewe").state == "3"

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/subscribe"})
    assert (await client.receive_json())["success"]
    snapshot = (await client.receive_json())["event"]
    assert snapshot["days"][0]["recipe"]["name"] == "Pad Kra Pao"
    assert [store["id"] for store in snapshot["stores"]] == ["rewe", "lidl"]

    async def call(operation: str, **args) -> tuple[dict, dict | None]:
        """Call an operation and return its result and the update it caused."""
        await client.send_json_auto_id(
            {"type": f"{DOMAIN}/call", "operation": operation, "args": args}
        )
        update = None
        while True:
            message = await client.receive_json()
            if message["type"] == "result":
                return message, update
            update = message

    result, update = await call("mark_cooked", date=MONDAY, rating=1)
    assert result["success"]
    assert update["event"]["days"][0]["rating"] == 1

    result, _ = await call("clear_day", date=TUESDAY)
    assert result["success"] is False


async def test_adhoc_meal_shops_and_cooks_without_touching_the_plan(
    hass: HomeAssistant, mcp: Client
) -> None:
    """A spontaneous meal joins the lists, cooking it ends up in the history."""
    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    await mcp.call("update_inventory", items=[{"name": "Paprika", "amount": 1, "unit": "Stk."}])

    meal = await mcp.call("add_adhoc_meal", recipe=LACHS)
    plan = await mcp.call("get_plan")
    assert [day["date"] for day in plan["days"]] == [MONDAY]
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Lachsfilet"]["buy_on"] is None  # Fresh, but needed now
    assert items["Eier"]["amount"] == "4 Stk."
    assert items["Paprika"]["amount"] == "2 Stk."  # One is at home
    assert {item["name"] for item in meal["shopping"]} >= {"Lachsfilet", "Eier"}

    result = await mcp.call("mark_adhoc_cooked", id=meal["id"], rating=3)
    assert result["taken_from_inventory"] == ["1 Stk. Paprika"]
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert "Lachsfilet" not in items
    assert items["Eier"]["amount"] == "2 Stk."

    context = await mcp.call("get_planning_context")
    assert context["adhoc_meals"] == []
    assert context["recent_meals"][-1]["title"] == "Lachs"
    lachs = next(item for item in context["recipes"] if item["name"] == "Lachs")
    assert lachs["last_cooked"] == "2026-11-01"
    assert lachs["average_rating"] == 3


async def test_adhoc_without_shopping_and_removal(mcp: Client) -> None:
    """With everything at home nothing is listed, removing frees the list again."""
    await mcp.call("upsert_recipe", **LACHS)
    meal = await mcp.call("add_adhoc_meal", recipe_id="lachs", shop=False, servings=4)
    assert meal["shopping"] == []
    assert (await mcp.call("get_shopping_list"))["items"] == []

    second = await mcp.call("add_adhoc_meal", recipe_id="lachs")
    assert (await mcp.call("get_shopping_list", store="rewe"))["items"]
    await mcp.call("remove_adhoc_meal", id=second["id"])
    assert (await mcp.call("get_shopping_list"))["items"] == []

    failed, error = await mcp.call_raw("add_adhoc_meal", recipe_id="gibt-es-nicht")
    assert failed
    assert "gibt-es-nicht" in error


async def test_old_stored_data_without_adhoc_still_loads(
    hass: HomeAssistant, mcp: Client, hass_storage
) -> None:
    """Data written before ad hoc meals existed keeps working."""
    await mcp.call("upsert_recipe", **LACHS)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass_storage[DOMAIN]["data"].pop("adhoc")
    hass_storage[DOMAIN]["data"].pop("cook_log")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (await mcp.call("search_recipes", query="Lachs"))["recipes"]


async def test_what_can_i_cook_ranks_by_what_is_at_home(mcp: Client) -> None:
    """Recipes that fit come first, what expires soon decides between them."""
    await mcp.call("upsert_recipe", **PAD_KRA_PAO)
    await mcp.call("upsert_recipe", **LACHS)
    await mcp.call(
        "update_inventory",
        items=[
            {"name": "Hackfleisch", "amount": 500, "unit": "g", "best_before": "2026-11-02"},
            {"name": "Thai-Basilikum", "amount": 1, "unit": "Bund"},
            {"name": "Eier", "amount": 1, "unit": "Stk."},
            {"name": "Paprika", "amount": 1, "unit": "kg"},
        ],
    )

    result = await mcp.call("what_can_i_cook")
    assert result["can_cook_now"] == []
    first, second = result["needs_a_little"]
    assert first["name"] == "Pad Kra Pao"
    assert first["missing"] == ["1 Stk. Eier"]  # Only what is still needed
    assert first["uses_expiring"] == ["Hackfleisch"]
    assert second["name"] == "Lachs"
    assert second["maybe_at_home"] == ["Paprika"]  # Other unit, cannot be compared
    assert "Lachsfilet" in " ".join(second["missing"])

    await mcp.call("update_inventory", items=[{"name": "Eier", "amount": 6, "unit": "Stk."}])
    result = await mcp.call("what_can_i_cook", max_missing=0)
    assert [item["name"] for item in result["can_cook_now"]] == ["Pad Kra Pao"]
    assert result["needs_a_little"] == []

    # Doubling the servings needs more than is at home.
    result = await mcp.call("what_can_i_cook", servings=4)
    pad = next(item for item in result["needs_a_little"] if item["name"] == "Pad Kra Pao")
    assert "100 g Hackfleisch" in pad["missing"]


async def test_cooking_session_survives_and_ends_with_the_meal(
    hass: HomeAssistant, mcp: Client, hass_ws_client, freezer
) -> None:
    """Any device continues where cooking stopped, the timer runs on the server."""
    await mcp.call("apply_week_plan", days=[{"date": MONDAY, "recipe": PAD_KRA_PAO}])
    await mcp.call("set_day", date=THURSDAY, recipe=LACHS)
    timers = async_capture_events(hass, EVENT_TIMER_FINISHED)
    client = await hass_ws_client(hass)

    async def snapshot() -> dict:
        await client.send_json_auto_id({"type": f"{DOMAIN}/subscribe"})
        subscription = (await client.receive_json())["id"]
        message = await client.receive_json()
        await client.send_json_auto_id(
            {"type": "unsubscribe_events", "subscription": subscription}
        )
        await client.receive_json()
        return message["event"]

    ends_at = dt_util.utcnow().timestamp() * 1000 + 300000
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/cooking",
            "session": {
                "client": "iphone",
                "date": MONDAY,
                "step": 1,
                "servings": 3,
                "timer_ends_at": ends_at,
                "timer_step": 1,
            },
        }
    )
    assert (await client.receive_json())["success"]
    assert (await snapshot())["cooking"]["step_count"] == 2

    # Closing everything: the session and the armed timer come back after a reload.
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    session = (await snapshot())["cooking"]
    assert (session["step"], session["servings"]) == (1, 3)
    assert session["title"] == "Pad Kra Pao"

    freezer.tick(301)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [event.data["title"] for event in timers] == ["Pad Kra Pao"]

    # The session follows its meal to another day and ends once it is cooked.
    await mcp.call("swap_days", first=MONDAY, second=TUESDAY)
    assert (await snapshot())["cooking"]["date"] == TUESDAY
    await mcp.call("mark_cooked", date=TUESDAY, rating=3)
    assert (await snapshot())["cooking"] is None


QUESADILLAS = {
    "name": "Quesadillas",
    "servings": 2,
    "minutes": 20,
    "ingredients": [
        {"name": "Hähnchenbrustfilet", "amount": 0.3, "unit": "kg", "store": "rewe"},
        {"name": "Knoblauch", "amount": 1, "unit": "Zehen", "store": "rewe"},
        {"name": "Zitrone", "amount": 0.5, "unit": "Stk.", "size": "mittelgroß"},
        {"name": "Neutrales Öl", "amount": 2, "unit": "EL", "staple": True},
    ],
    "steps": [
        {
            "text": "1 EL Öl erhitzen, Hähnchen anbraten.",
            "minutes": 6,
            "uses": [{"name": "Hähnchen"}, {"name": "neutrales öl", "amount": 1}],
        },
        {
            "text": "Im Airfryer knusprig backen.",
            "minutes": 8,
            "appliance": "Airfryer",
            "setting": "190 °C",
        },
    ],
    "appliances": ["Thermomix"],
}


async def test_appliances_reach_the_planner_and_unknown_ones_are_flagged(
    mcp: Client,
) -> None:
    """The planner knows the appliances and hears about ones the household lacks."""
    result = await mcp.call("upsert_recipe", **QUESADILLAS)
    assert "missing_appliances" not in result  # Nothing listed yet, nothing to check

    result = await mcp.call(
        "set_appliances",
        appliances=[
            {"name": "Airfryer", "note": "5,5 l"},
            {"name": " Backofen "},
            {"name": "airfryer"},
        ],
    )
    assert result["appliances"] == [
        {"name": "Airfryer", "note": "5,5 l"},
        {"name": "Backofen", "note": ""},
    ]
    context = await mcp.call("get_planning_context")
    assert [item["name"] for item in context["appliances"]] == ["Airfryer", "Backofen"]

    result = await mcp.call("set_day", date=MONDAY, recipe=QUESADILLAS)
    assert result["missing_appliances"] == ["Thermomix"]
    recipe = await mcp.call("get_recipe", recipe_id="quesadillas")
    assert recipe["appliances"] == ["Thermomix", "Airfryer"]

    result = await mcp.call(
        "upsert_recipe", **{**QUESADILLAS, "appliances": []}
    )
    assert "missing_appliances" not in result


async def test_steps_carry_their_ingredients_and_units_read_naturally(
    mcp: Client,
) -> None:
    """Each step knows what goes in, counted units are singular and bought whole."""
    await mcp.call("set_day", date=MONDAY, recipe=QUESADILLAS)
    recipe = await mcp.call("get_recipe", recipe_id="quesadillas")
    assert recipe["steps"][0]["uses"] == [
        {"name": "Hähnchenbrustfilet", "amount": None},
        {"name": "Neutrales Öl", "amount": 1},
    ]
    assert "uses" not in recipe["steps"][1]
    knoblauch, zitrone = recipe["ingredients"][1:3]
    assert knoblauch["unit"] == "Zehe"
    assert zitrone["size"] == "mittelgroß"

    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Knoblauch"]["amount"] == "1 Zehe"
    assert items["Zitrone"]["amount"] == "1 Stk."  # Half a lemon is still one to buy

    await mcp.call("set_day", date=TUESDAY, recipe=QUESADILLAS, servings=6)
    items = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    assert items["Knoblauch"]["amount"] == "4 Zehen"
    assert items["Zitrone"]["amount"] == "2 Stk."

    failed, error = await mcp.call_raw(
        "upsert_recipe",
        **{**QUESADILLAS, "steps": [{"text": "Braten", "uses": [{"name": "Tofu"}]}]},
    )
    assert failed
    assert "Tofu" in error


async def test_old_units_are_brought_in_line_on_load(
    hass: HomeAssistant, mcp: Client, hass_storage
) -> None:
    """Plural units stored earlier merge with the singular ones, ticks included."""
    await mcp.call("set_day", date=MONDAY, recipe=QUESADILLAS)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # Ticks from before purchases went into the inventory.
    data = hass_storage[DOMAIN]["data"]
    data["recipes"]["quesadillas"]["ingredients"][1]["unit"] = "Zehen"
    data["bought"] = {"knoblauch|Zehen|rewe": 1}
    data["inventory"] = [
        {
            "id": "1",
            "name": "Tomaten",
            "amount": 2,
            "unit": "Dosen",
            "location": "Vorrat",
            "best_before": None,
            "updated_at": "2026-11-01T09:00:00+00:00",
        }
    ]
    for key in ("appliances", "purchases", "consumed_until"):
        data.pop(key)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    inventory = (await mcp.call("get_inventory"))["items"]
    assert inventory[0]["unit"] == "Dose"
    items = by_name(
        (await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"]
    )
    assert items["Knoblauch"]["done"] is True
    assert (await mcp.call("get_planning_context"))["appliances"] == []


async def test_every_product_is_one_row_however_many_recipes_need_it(
    hass: HomeAssistant, mcp: Client
) -> None:
    """One row per product: recipes, trips and own entries are folded into it."""
    huhn = {"name": "Hähnchenbrustfilet", "amount": 350, "unit": "g", "store": "rewe",
            "section": "Fleisch und Fisch", "fresh": True}
    pfanne = {"name": "Pfanne", "servings": 2, "minutes": 20, "steps": [{"text": "Braten"}],
              "ingredients": [huhn, {"name": "Zwiebel", "amount": 1, "unit": "Stk.", "store": "rewe"}]}
    wraps = {"name": "Wraps", "servings": 2, "minutes": 20, "steps": [{"text": "Rollen"}],
             "ingredients": [{**huhn, "amount": 300}]}
    nudeln = {"name": "Nudeln", "servings": 2, "minutes": 20, "steps": [{"text": "Kochen"}],
              "ingredients": [{**huhn, "amount": 200}]}
    await mcp.call("apply_week_plan", days=[
        {"date": MONDAY, "recipe": pfanne},
        {"date": THURSDAY, "recipe": wraps},
        {"date": FRIDAY, "recipe": nudeln},
    ])
    await mcp.call("add_shopping_items", items=[{"name": "Zwiebeln", "amount": 2, "unit": "Stk.", "store": "rewe"}])

    items = (await mcp.call("get_shopping_list", store="rewe"))["items"]
    rows = by_name(items)  # Fails on any second row with the same name
    assert set(rows) == {"Hähnchenbrustfilet", "Zwiebel"}
    huhn_row = rows["Hähnchenbrustfilet"]
    assert huhn_row["amount"] == "350 g"  # Monday's part is due now
    assert huhn_row["buy_on"] is None
    assert huhn_row["later"] == [{"buy_on": WEDNESDAY, "amount": "500 g"}]
    assert huhn_row["for"] == ["Pfanne", "Wraps", "Nudeln"]
    assert rows["Zwiebel"]["amount"] == "3 Stk."  # Own entry and plan add up
    await hass.async_block_till_done()
    fresh = hass.states.get("sensor.kuchenplan_frischekauf_offen")
    assert fresh.state == "1"  # The chicken still waits for Wednesday
    assert fresh.attributes["next_trip"] == WEDNESDAY

    # Ticking buys what is due now, the fresh part stays in the same row.
    await mcp.call("set_shopping_item_done", id=huhn_row["id"])
    rows = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])
    assert rows["Hähnchenbrustfilet"]["amount"] == "500 g"
    assert rows["Hähnchenbrustfilet"]["buy_on"] == WEDNESDAY
    assert rows["Hähnchenbrustfilet"]["done"] is False
    assert rows["Hähnchenbrustfilet"]["later"] == []

    # The own entry and the plan part are ticked and removed together.
    await mcp.call("set_shopping_item_done", id=rows["Zwiebel"]["id"])
    rows = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])
    assert rows["Zwiebel"]["done"] is True
    await mcp.call("remove_shopping_items", ids=[rows["Zwiebel"]["id"]])
    rows = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])
    assert "Zwiebel" not in rows


async def test_whole_packs_leave_a_leftover_at_home(
    hass: HomeAssistant, mcp: Client, freezer
) -> None:
    """Ticking keeps the bought food for its meals, the rest of the pack goes home."""
    huhn = {"name": "Hähnchenbrustfilet", "amount": 350, "unit": "g", "store": "rewe",
            "section": "Fleisch und Fisch", "pack": {"amount": 400, "price": 4.49}}
    pfanne = {"name": "Pfanne", "servings": 2, "minutes": 20, "steps": [{"text": "Braten"}],
              "ingredients": [huhn]}
    wraps = {"name": "Wraps", "servings": 2, "minutes": 20, "steps": [{"text": "Rollen"}],
             "ingredients": [{**huhn, "amount": 300}]}
    await mcp.call("apply_week_plan", days=[
        {"date": MONDAY, "recipe": pfanne},
        {"date": TUESDAY, "recipe": wraps},
    ])
    result = await mcp.call("get_shopping_list", store="rewe")
    row = by_name(result["items"])["Hähnchenbrustfilet"]
    assert row["amount"] == "2 × 400 g"
    assert (row["need"], row["left_over"], row["price"]) == ("650 g", "150 g", 8.98)
    assert result["estimates"]["rewe"] == {"total": 8.98, "priced": 1, "open": 1}

    await mcp.call("set_shopping_item_done", id=row["id"])
    inventory = (await mcp.call("get_inventory"))["items"]
    assert [(item["name"], item["amount"], item["location"]) for item in inventory] == [
        ("Hähnchenbrustfilet", 150, "Kühlschrank")
    ]
    rows = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])
    assert rows["Hähnchenbrustfilet"]["done"] is True
    assert rows["Hähnchenbrustfilet"]["id"] == row["id"]  # Same row, so it can be unticked

    # Unticking takes the leftover back out, ticking again puts it back.
    await mcp.call("set_shopping_item_done", id=row["id"], done=False)
    assert (await mcp.call("get_inventory"))["items"] == []
    await mcp.call("set_shopping_item_done", id=row["id"])

    # Cooking uses what was bought for the meal, never the leftover.
    await mcp.call("mark_cooked", date=MONDAY, rating=3)
    assert (await mcp.call("get_inventory"))["items"][0]["amount"] == 150
    rows = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])
    assert rows["Hähnchenbrustfilet"]["done"] is True  # Tuesday's part is still bought

    # Days later the test client's token has expired, the services still work.
    freezer.move_to("2026-11-04 00:00:30+01:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    async def amount_left() -> float:
        response = await hass.services.async_call(
            DOMAIN, "get_inventory", {}, blocking=True, return_response=True
        )
        return response["items"][0]["amount"]

    assert await amount_left() == 150  # Tuesday was eaten from what was bought for it
    await hass.services.async_call(
        DOMAIN, "mark_cooked", {"date": TUESDAY}, blocking=True
    )
    assert await amount_left() == 150  # Marked late, nothing is taken twice


async def test_a_meal_that_was_not_bought_for_uses_the_inventory(
    hass: HomeAssistant, mcp: Client, freezer
) -> None:
    """What the plan took from home leaves home once the day is over."""
    await mcp.call("update_inventory", items=[{"name": "Hackfleisch", "amount": 500, "unit": "g"}])
    await mcp.call("set_day", date=MONDAY, recipe=PAD_KRA_PAO)
    freezer.move_to("2026-11-03 00:00:30+01:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    response = await hass.services.async_call(
        DOMAIN, "get_inventory", {}, blocking=True, return_response=True
    )
    assert response["items"][0]["amount"] == 200


async def test_meals_before_the_update_are_not_taken_from_the_inventory(
    hass: HomeAssistant, mcp: Client, hass_storage
) -> None:
    """Old planned days do not empty the fridge on the first start of this version."""
    await mcp.call("set_day", date=MONDAY, recipe=PAD_KRA_PAO)
    await mcp.call("update_inventory", items=[{"name": "Hackfleisch", "amount": 500, "unit": "g"}])
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    data = hass_storage[DOMAIN]["data"]
    data["days"]["2026-10-30"] = {**data["days"][MONDAY], "date": "2026-10-30"}
    data.pop("consumed_until")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (await mcp.call("get_inventory"))["items"][0]["amount"] == 500


async def test_recipes_can_be_deleted_and_show_how_they_went(
    hass: HomeAssistant, mcp: Client, hass_ws_client
) -> None:
    """Ratings and comments are kept per recipe, deleting keeps past meals readable."""
    await mcp.call("apply_week_plan", days=[
        {"date": MONDAY, "recipe": PAD_KRA_PAO},
        {"date": TUESDAY, "recipe_id": "pad_kra_pao"},
    ])
    await mcp.call("mark_cooked", date=MONDAY, rating=3, comment="Mehr Basilikum")
    await mcp.call("mark_cooked", date=TUESDAY, rating=2)

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/subscribe"})
    await client.receive_json()
    recipe = (await client.receive_json())["event"]["recipes"][0]
    assert (recipe["times_cooked"], recipe["last_rating"]) == (2, 2)
    assert [(item["date"], item["rating"], item["comment"]) for item in recipe["history"]] == [
        (TUESDAY, 2, None),
        (MONDAY, 3, "Mehr Basilikum"),
    ]

    await mcp.call("set_day", date=THURSDAY, recipe_id="pad_kra_pao")
    failed, error = await mcp.call_raw("delete_recipe", recipe_id="pad_kra_pao")
    assert failed and THURSDAY in error  # Still planned
    await mcp.call("clear_day", date=THURSDAY)
    await mcp.call("delete_recipe", recipe_id="pad_kra_pao")
    assert (await mcp.call("search_recipes", query="Pad"))["recipes"] == []
    days = (await mcp.call("get_plan", start=MONDAY, end=TUESDAY))["days"]
    assert [day["title"] for day in days] == ["Pad Kra Pao", "Pad Kra Pao"]


async def test_flour_in_millilitres_is_refused(mcp: Client) -> None:
    """Dry goods in ml are a mistake no cook would make."""
    kuchen = {"name": "Kuchen", "servings": 4, "minutes": 60, "steps": [{"text": "Backen"}],
              "ingredients": [{"name": "Weizenmehl Type 405", "amount": 250, "unit": "ml"},
                              {"name": "Milch", "amount": 200, "unit": "ml"}]}
    failed, error = await mcp.call_raw("upsert_recipe", **kuchen)
    assert failed and "Weizenmehl" in error and "Milch in" not in error
    kuchen["ingredients"][0]["unit"] = "g"
    await mcp.call("upsert_recipe", **kuchen)


@pytest.mark.parametrize(
    ("name", "unit", "wrong"),
    [
        ("Zucchini", "g", True),
        ("Rote Paprika", "g", True),
        ("Zwiebeln", "kg", True),
        ("Kokosmilch", "g", True),
        ("Gemüsebrühe", "g", True),
        ("Rapsöl", "g", True),
        ("Eier", "g", True),
        ("Hackfleisch", "ml", True),
        ("Zucker", "l", True),
        ("Röstzwiebeln", "g", False),
        ("Paprikapulver", "TL", False),
        ("Zucchini", "Stk.", False),
        ("Knoblauch", "Zehen", False),
        ("Milch", "ml", False),
        ("Eigelb", "Stk.", False),
        ("Milchreis", "g", False),
        ("Kartoffeln", "g", False),
        ("Gehackte Tomaten", "g", False),
    ],
)
def test_units_must_fit_the_ingredient(name: str, unit: str, wrong: bool) -> None:
    """Every unit is checked in both directions, not only flour in ml."""
    from custom_components.kuechenplan.store import unit_mistakes

    assert bool(unit_mistakes([{"name": name, "unit": unit}])) is wrong


async def test_ticking_covers_exactly_the_row_that_was_ticked(mcp: Client) -> None:
    """Regressions from review: stores, trips, own entries and late own entries."""
    hack = {"name": "Hackfleisch", "amount": 300, "unit": "g", "store": "rewe",
            "section": "Fleisch und Fisch"}
    meal = {"servings": 2, "minutes": 20, "steps": [{"text": "Braten"}]}
    # Monday's Hackfleisch moves to Lidl through an offer, Tuesday's stays at REWE.
    await mcp.call("apply_week_plan", days=[
        {"date": MONDAY, "recipe": {**meal, "name": "Chili", "ingredients": [hack]},
         "offers": [{"item": "Hackfleisch", "store": "lidl", "label": "-30 %"}]},
        {"date": TUESDAY, "recipe": {**meal, "name": "Bolognese", "ingredients": [hack]}},
    ])
    rewe = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    await mcp.call("set_shopping_item_done", id=rewe["Hackfleisch"]["id"])
    lidl = by_name((await mcp.call("get_shopping_list", store="lidl", include_done=True))["items"])
    rewe = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])
    assert (lidl["Hackfleisch"]["done"], rewe["Hackfleisch"]["done"]) == (False, True)

    # A late own entry of the same product joins the row without an error.
    result = await mcp.call("add_shopping_items", items=[
        {"name": "Hackfleisch", "amount": 100, "unit": "g", "store": "lidl", "buy_on": WEDNESDAY}
    ])
    assert result["items"][0]["name"] == "Hackfleisch"

    # Ticking a row with a plan part and an own entry says what was bought, once.
    await mcp.call("set_day", date=THURSDAY, recipe={
        **meal, "name": "Suppe",
        "ingredients": [{"name": "Zwiebel", "amount": 1, "unit": "Stk.", "store": "rewe"}]})
    await mcp.call("add_shopping_items", items=[{"name": "Zwiebeln", "amount": 2, "unit": "Stk.", "store": "rewe"}])
    row = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])["Zwiebel"]
    await mcp.call("set_shopping_item_done", id=row["id"])
    row = by_name((await mcp.call("get_shopping_list", store="rewe", include_done=True))["items"])["Zwiebel"]
    assert (row["done"], row["amount"]) == (True, "3 Stk.")


async def test_packs_count_own_entries_and_fresh_parts_stay_apart(mcp: Client) -> None:
    """The pack rounding covers everything due, a due tick leaves the fresh part open."""
    huhn = {"name": "Hähnchenbrustfilet", "amount": 300, "unit": "g", "store": "rewe",
            "section": "Fleisch und Fisch", "fresh": True, "pack": {"amount": 400}}
    meal = {"servings": 2, "minutes": 20, "steps": [{"text": "Braten"}]}
    await mcp.call("apply_week_plan", days=[
        {"date": THURSDAY, "recipe": {**meal, "name": "Curry", "ingredients": [huhn]}},
        {"date": FRIDAY, "recipe": {**meal, "name": "Wraps", "ingredients": [{**huhn, "amount": 200, "fresh": False}]}},
    ])
    await mcp.call("add_shopping_items", items=[{"name": "Hähnchenbrustfilet", "amount": 250, "unit": "g", "store": "rewe"}])
    row = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])["Hähnchenbrustfilet"]
    assert (row["amount"], row["need"], row["left_over"]) == ("2 × 400 g", "450 g", "350 g")
    assert row["later"] == [{"buy_on": WEDNESDAY, "amount": "300 g"}]

    await mcp.call("set_shopping_item_done", id=row["id"])
    # The 350 g left over cover Thursday, Wednesday's trip needs no chicken anymore.
    assert "Hähnchenbrustfilet" not in by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    inventory = (await mcp.call("get_inventory"))["items"]
    assert [(item["name"], item["amount"]) for item in inventory] == [("Hähnchenbrustfilet", 350)]


async def test_renaming_and_removing_stores_loses_nothing(
    hass: HomeAssistant, mcp: Client
) -> None:
    """REWE and Lidl become one store called Einkauf, ticks and own entries stay."""
    await mcp.call("apply_week_plan", days=[
        {"date": MONDAY, "recipe": PAD_KRA_PAO},
        {"date": THURSDAY, "recipe": LACHS,
         "offers": [{"item": "Paprika", "store": "lidl", "label": "-25 %"}]},
    ])
    rewe = by_name((await mcp.call("get_shopping_list", store="rewe"))["items"])
    await mcp.call("set_shopping_item_done", id=rewe["Hackfleisch"]["id"])
    await mcp.call("add_shopping_items", items=[{"name": "Kaffee", "store": "lidl"}])

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_STORES: "Einkauf"}
    )
    await hass.async_block_till_done()

    items = by_name(
        (await mcp.call("get_shopping_list", include_done=True))["items"]
    )
    assert {item["store"] for item in items.values()} == {"einkauf"}
    assert items["Hackfleisch"]["done"] is True
    assert items["Kaffee"]["done"] is False
    assert set(items) >= {"Paprika", "Eier", "Lachsfilet", "Thai-Basilikum"}
    state = hass.states.get("todo.kuchenplan_einkauf")
    assert state is not None and state.state == str(
        sum(not item["done"] for item in items.values())
    )
