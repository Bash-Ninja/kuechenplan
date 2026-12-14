"""Household data of the Küchenplan integration and the logic working on it."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha1
from math import ceil
import re
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, slugify
from homeassistant.util.ulid import ulid_now

from .const import (
    ADHOC_RETENTION_DAYS,
    COOKING_RETENTION_HOURS,
    DEFAULT_LOCATION,
    DEFAULT_SECTIONS,
    DOMAIN,
    EVENT_TIMER_FINISHED,
    EXPIRING_DAYS,
    FALLBACK_SECTION,
    HISTORY_DAYS,
    LOCATIONS,
    MANUAL_DONE_RETENTION_DAYS,
    PLAN_HORIZON_DAYS,
    RECENT_MEAL_DAYS,
    SIGNAL_UPDATED,
    STATUS_COOKED,
    STATUS_PLANNED,
)

STORAGE_VERSION = 1
SAVE_DELAY = 1
EPSILON = 0.001

# Everything is stored in a base unit, so 500 g and 1 kg add up.
UNITS = {
    "g": ("g", 1),
    "kg": ("g", 1000),
    "ml": ("ml", 1),
    "l": ("ml", 1000),
    "stk": ("Stk.", 1),
    "stk.": ("Stk.", 1),
    "stück": ("Stk.", 1),
    "stueck": ("Stk.", 1),
}
# Counted units are stored in the singular, so 1 Zehe and 2 Zehen add up.
PLURALS = {
    "Zehe": "Zehen",
    "Dose": "Dosen",
    "Packung": "Packungen",
    "Prise": "Prisen",
    "Scheibe": "Scheiben",
    "Flasche": "Flaschen",
    "Glas": "Gläser",
    "Knolle": "Knollen",
    "Stange": "Stangen",
    "Tube": "Tuben",
    "Kugel": "Kugeln",
    "Tasse": "Tassen",
    "Zweig": "Zweige",
    "Blatt": "Blätter",
    "Kopf": "Köpfe",
    "Becher": "Becher",
    "Beutel": "Beutel",
    "Bund": "Bund",
}
for _singular, _plural in PLURALS.items():
    UNITS[_singular.casefold()] = (_singular, 1)
    UNITS[_plural.casefold()] = (_singular, 1)
# Nobody buys half a can, the shopping list rounds these up.
BOUGHT_WHOLE = {
    "Stk.",
    *(unit for unit in PLURALS if unit not in ("Prise", "Tasse")),
}


@dataclass(frozen=True)
class Settings:
    """Settings from the config entry."""

    stores: dict[str, str]
    plan_weekdays: list[int]
    fresh_weekday: int
    audit_interval_days: int


def name_key(name: str) -> str:
    """Return the form of a name used to compare it."""
    return " ".join(name.casefold().split())


# Units no cook would use for these ingredients, and what to use instead.
UNIT_RULES: tuple[tuple[tuple[str, ...], frozenset[str], str], ...] = (
    (
        (
            "mehl", "zucker", "salz", "reis", "nudeln", "pasta", "spaghetti",
            "tagliatelle", "penne", "rigatoni", "käse", "parmesan", "emmentaler",
            "gouda", "cheddar", "mozzarella", "feta", "haferflocken", "grieß",
            "speisestärke", "backpulver", "natron", "kakao", "paniermehl",
            "semmelbrösel", "couscous", "bulgur", "linsen", "quinoa", "nüsse",
            "mandeln", "butter", "pfeffer", "paprikapulver", "oregano", "zimt",
            "kreuzkümmel", "currypulver",
        ),
        frozenset({"ml"}),
        "g, EL or TL",
    ),
    (
        (
            "milch", "wasser", "brühe", "fond", "wein", "weißwein", "rotwein", "essig",
            "weinessig", "saft", "sojasauce", "sahne", "kochsahne", "schlagsahne",
            "öl", "olivenöl", "sonnenblumenöl",
        ),
        frozenset({"g"}),
        "ml, EL or TL",
    ),
    (
        (
            "zucchini", "zwiebel", "paprika", "möhre", "karotte", "gurke",
            "salatgurke", "aubergine", "zitrone", "limette", "apfel", "birne",
            "avocado", "lauch", "porree", "fenchel", "kohlrabi", "banane", "orange",
            "mango", "knoblauch",
        ),
        frozenset({"g", "ml"}),
        "pieces like ½ or 1 (Stk.), Zehe for garlic",
    ),
    (("ei", "eier"), frozenset({"g", "ml"}), "Stk."),
    (
        (
            "hähnchen", "hähnchenbrust", "hähnchenbrustfilet", "hackfleisch",
            "rinderhack", "lachs", "lachsfilet", "steak", "rinderhüftsteak",
            "schnitzel", "speck", "schinken", "garnelen",
        ),
        frozenset({"ml"}),
        "g",
    ),
)


def _names_the(word: str, rule: str) -> bool:
    """Return if a word of a name is the ingredient of a rule.

    Plurals count, and so do compounds, whose last part is what they are:
    Weizenmehl is flour, Kokosmilch is milk. Röstzwiebeln are not onions.
    """
    if word.startswith("röst"):
        return False
    stems = [word[: len(word) - cut] for cut in range(3) if len(word) - cut >= len(rule)]
    if len(rule) < 3 and rule != "öl":
        return word == rule or word in (rule + "er", rule + "n")
    return any(stem == rule or stem.endswith(rule) for stem in stems)


def unit_mistakes(ingredients: list[dict[str, Any]]) -> list[str]:
    """Return ingredients with a unit no cook would use, like flour in ml."""
    mistakes = []
    for ingredient in ingredients:
        unit = normalize_amount(None, ingredient.get("unit"))[1]
        if unit is None:
            continue
        words = re.findall(r"[a-zäöüß]+", re.sub(r"\(.*?\)", " ", name_key(ingredient["name"])))
        for names, wrong, instead in UNIT_RULES:
            if unit in wrong and any(
                _names_the(word, rule) for word in words for rule in names
            ):
                mistakes.append(f"{ingredient['name']} in {unit}: use {instead}")
                break
    return mistakes


def product_key(name: str) -> str:
    """Return a key under which Zwiebel, Zwiebeln and Zwiebeln (rot) are one product."""
    words = re.sub(r"\(.*?\)", " ", name_key(name)).split()
    if not words:
        return name_key(name)
    last = words[-1]
    if len(last) > 4 and last[-2:] in ("en", "ln", "rn", "ns"):
        words[-1] = last[:-1]
    return " ".join(words)


def normalize_amount(
    amount: float | None, unit: str | None
) -> tuple[float | None, str | None]:
    """Convert an amount to its base unit."""
    if not unit or not unit.strip():
        return amount, None
    unit = unit.strip()
    base, factor = UNITS.get(unit.casefold(), (unit, 1))
    return (None if amount is None else round(amount * factor, 3)), base


def format_amount(amount: float | None, unit: str | None) -> str:
    """Return an amount for display."""
    if amount is None:
        return unit or ""
    if unit == "g" and amount >= 1000:
        amount, unit = amount / 1000, "kg"
    elif unit == "ml" and amount >= 1000:
        amount, unit = amount / 1000, "l"
    elif unit in PLURALS and amount > 1 + EPSILON:
        unit = PLURALS[unit]
    text = f"{round(amount, 2):g}".replace(".", ",")
    if unit not in ("g", "kg", "ml", "l"):
        # Half a lemon, not 0,5 of one.
        whole = int(amount + EPSILON)
        if fraction := FRACTIONS.get(round(amount - whole, 2)):
            text = f"{whole or ''}{fraction}"
    return f"{text} {unit}" if unit else text


FRACTIONS = {0.25: "¼", 0.5: "½", 0.75: "¾"}


def parse_date(value: str) -> date:
    """Parse an ISO date from a caller."""
    try:
        return date.fromisoformat(value)
    except ValueError as err:
        raise HomeAssistantError(f"Invalid date, expected YYYY-MM-DD: {value}") from err


class KuechenplanStore:
    """Hold recipes, plan, shopping and inventory, and keep them consistent."""

    def __init__(self, hass: HomeAssistant, settings: Settings) -> None:
        """Initialize the store."""
        self.hass = hass
        self.settings = settings
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, DOMAIN, private=True
        )
        self.recipes: dict[str, dict[str, Any]] = {}
        self.days: dict[str, dict[str, Any]] = {}
        self.manual: list[dict[str, Any]] = []
        self.bought: dict[str, float] = {}
        self.hidden: dict[str, float] = {}
        self.inventory: list[dict[str, Any]] = []
        self.audit: dict[str, Any] = {"last_at": None, "counted": 0}
        self.preferences = ""
        self.store_sections: dict[str, list[str]] = {}
        self.adhoc: list[dict[str, Any]] = []
        self.cook_log: list[dict[str, Any]] = []
        self.cooking: dict[str, Any] | None = None
        self.appliances: list[dict[str, Any]] = []
        self.purchases: list[dict[str, Any]] = []
        self.consumed_until: str | None = None
        self._cancel_timer: Callable[[], None] | None = None
        self.shopping: list[dict[str, Any]] = []

    async def async_load(self) -> None:
        """Load the stored data."""
        if (data := await self._store.async_load()) is not None:
            self.recipes = data["recipes"]
            self.days = data["days"]
            self.manual = data["manual"]
            self.bought = data["bought"]
            self.hidden = data["hidden"]
            self.inventory = data["inventory"]
            self.audit = data["audit"]
            self.preferences = data["preferences"]
            self.store_sections = data["store_sections"]
            self.adhoc = data.get("adhoc", [])
            self.cook_log = data.get("cook_log", [])
            self.cooking = data.get("cooking")
            self.appliances = data.get("appliances", [])
            self.purchases = data.get("purchases", [])
            self.consumed_until = data.get("consumed_until")
            self._normalize_units()
            self._adopt_removed_stores()
        self.async_refresh(notify=False)
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._arm_timer()

    def _adopt_removed_stores(self) -> None:
        """Give what belonged to a removed or renamed store to the first store.

        Store IDs come from their names, so renaming REWE to Einkauf is a new
        store as far as the data goes; nothing on the lists may get lost by it.
        """
        known = self.settings.stores
        first = next(iter(known))

        def _store(store: str) -> str:
            return store if store in known else first

        for recipe in self.recipes.values():
            for ingredient in recipe["ingredients"]:
                ingredient["store"] = _store(ingredient["store"])
        for item in self.manual:
            item["store"] = _store(item["store"])
        for amounts in (self.bought, self.hidden):
            merged: dict[str, float] = {}
            for base, value in amounts.items():
                name, unit, store = base.rsplit("|", 2)
                key = f"{name}|{unit}|{_store(store)}"
                merged[key] = round(merged.get(key, 0) + value, 3)
            amounts.clear()
            amounts.update(merged)
        for store in [store for store in self.store_sections if store not in known]:
            self.store_sections.setdefault(first, self.store_sections.pop(store))

    def _normalize_units(self) -> None:
        """Bring units written before the singular forms existed in line."""
        for recipe in self.recipes.values():
            for ingredient in recipe["ingredients"]:
                ingredient["unit"] = normalize_amount(None, ingredient["unit"])[1]
        for item in [*self.inventory, *self.manual]:
            item["unit"] = normalize_amount(None, item["unit"])[1]

        def _key(base: str) -> str:
            name, _, rest = base.partition("|")
            unit, _, store = rest.partition("|")
            return f"{name}|{normalize_amount(None, unit)[1] or ''}|{store}"

        for amounts in (self.bought, self.hidden):
            merged: dict[str, float] = {}
            for base, value in amounts.items():
                merged[_key(base)] = merged.get(_key(base), 0) + value
            amounts.clear()
            amounts.update(merged)

    @callback
    def async_refresh(self, notify: bool = True) -> None:
        """Bring date dependent data up to date, runs at startup and midnight."""
        cutoff = (self.today() - timedelta(days=HISTORY_DAYS)).isoformat()
        self.days = {key: day for key, day in self.days.items() if key >= cutoff}
        self.cook_log = [meal for meal in self.cook_log if meal["date"] >= cutoff]
        stale = (
            dt_util.utcnow() - timedelta(days=ADHOC_RETENTION_DAYS)
        ).isoformat()
        self.adhoc = [meal for meal in self.adhoc if meal["created_at"] >= stale]
        oldest = (
            dt_util.utcnow() - timedelta(hours=COOKING_RETENTION_HOURS)
        ).isoformat()
        if self.cooking and (
            self.cooking["updated_at"] < oldest or self.cooking_view() is None
        ):
            self.cooking = None
        self._consume_past_meals()
        self._rebuild_shopping()
        if notify:
            self._async_changed()

    def _consume_past_meals(self) -> None:
        """Take meals nobody marked as cooked out of the inventory once their day is over.

        Bought food goes into the inventory, so it has to leave it again, or the
        lists would think last week's chicken is still in the fridge.
        """
        today = self.today().isoformat()
        # Only days after this version first ran, older plans predate the bookkeeping.
        since = self.consumed_until or today
        for key in sorted(self.days):
            day = self.days[key]
            if (
                since <= key < today
                and day["status"] == STATUS_PLANNED
                and not day.get("consumed")
            ):
                self._consume_inventory(day)
                day["consumed"] = True
        self.consumed_until = today

    @staticmethod
    def today() -> date:
        """Return the local date."""
        return dt_util.now().date()

    # --- Plan ---

    def _meal_recipe(self, day: dict[str, Any]) -> dict[str, Any] | None:
        """Return the recipe of a planned day."""
        return self.recipes.get(day["recipe_id"]) if day.get("recipe_id") else None

    def day_view(self, day: dict[str, Any]) -> dict[str, Any]:
        """Return a day with its recipe, ready for display."""
        recipe = self._meal_recipe(day)
        title = recipe["name"] if recipe else day.get("title") or "Unbekannt"
        minutes = recipe["minutes"] if recipe else None
        return {
            **day,
            "title": title,
            "label": f"{title} ({minutes} Min.)" if minutes else title,
            "minutes": minutes,
            "rice": bool(recipe and recipe.get("rice")),
            "recipe": recipe,
        }

    def get_day(self, when: date) -> dict[str, Any] | None:
        """Return a day for display, or None if nothing is planned."""
        day = self.days.get(when.isoformat())
        return self.day_view(day) if day else None

    def days_between(self, start: date, end: date) -> list[dict[str, Any]]:
        """Return the planned days of a period, both ends included."""
        return [
            self.day_view(self.days[key])
            for key in sorted(self.days)
            if start.isoformat() <= key <= end.isoformat()
        ]

    def next_plan_day(self) -> date:
        """Return the next day after today that should have a meal."""
        when = self.today() + timedelta(days=1)
        for _ in range(7):
            if when.weekday() in self.settings.plan_weekdays:
                break
            when += timedelta(days=1)
        return when

    def plan_missing(self) -> bool:
        """Return if the next day that should have a meal has none."""
        return self.next_plan_day().isoformat() not in self.days

    @callback
    def async_upsert_recipe(self, recipe: dict[str, Any]) -> str:
        """Add or replace a recipe and return its ID."""
        recipe_id = self._store_recipe(recipe)
        self._rebuild_shopping()
        self._async_changed()
        return recipe_id

    def _store_recipe(self, recipe: dict[str, Any]) -> str:
        """Normalize and store a recipe."""
        recipe_id = recipe.get("id") or slugify(recipe["name"])
        if wrong := unit_mistakes(recipe["ingredients"]):
            raise HomeAssistantError(
                f"{recipe['name']}: units no cook would use. " + "; ".join(wrong)
            )
        ingredients = []
        for ingredient in recipe["ingredients"]:
            amount, unit = normalize_amount(
                ingredient.get("amount"), ingredient.get("unit")
            )
            ingredients.append(
                {
                    "name": ingredient["name"],
                    "amount": amount,
                    "unit": unit,
                    "size": ingredient.get("size") or None,
                    "pack": self._pack(ingredient.get("pack"), ingredient.get("unit")),
                    "store": self._known_store(ingredient.get("store")),
                    "section": ingredient.get("section") or FALLBACK_SECTION,
                    "fresh": ingredient.get("fresh", False),
                    "staple": ingredient.get("staple", False),
                }
            )
        steps = [
            self._build_step(step, recipe["ingredients"], ingredients)
            for step in recipe["steps"]
        ]
        appliances: list[str] = []
        for name in [
            *recipe.get("appliances", []),
            *(step["appliance"] for step in steps if step.get("appliance")),
        ]:
            if name_key(name) not in map(name_key, appliances):
                appliances.append(name)
        self.recipes[recipe_id] = {
            "id": recipe_id,
            "name": recipe["name"],
            "summary": recipe.get("summary", ""),
            "servings": recipe["servings"],
            "minutes": recipe["minutes"],
            "ingredients": ingredients,
            "steps": steps,
            "tags": recipe.get("tags", []),
            "rice": recipe.get("rice", False),
            "appliances": appliances,
            "source": recipe.get("source"),
        }
        return recipe_id

    @staticmethod
    def _pack(pack: dict[str, Any] | None, unit: str | None) -> dict[str, Any] | None:
        """Store a pack size in the ingredient's base unit, or drop it if they differ."""
        if not pack:
            return None
        amount, pack_unit = normalize_amount(pack["amount"], pack.get("unit") or unit)
        if pack_unit != normalize_amount(None, unit)[1]:
            return None
        return {
            "amount": amount,
            "unit": pack_unit,
            "price": pack.get("price"),
            "label": pack.get("label") or None,
        }

    @staticmethod
    def _build_step(
        step: dict[str, Any],
        given: list[dict[str, Any]],
        ingredients: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Normalize a step, its ingredients must be ones of the recipe."""
        built = {key: value for key, value in step.items() if key != "uses"}
        uses = []
        for use in step.get("uses", []):
            wanted = name_key(use["name"])
            matches = [
                index
                for index, item in enumerate(ingredients)
                if name_key(item["name"]) == wanted
            ] or [
                index
                for index, item in enumerate(ingredients)
                if wanted in name_key(item["name"])
            ]
            if len(matches) != 1:
                raise HomeAssistantError(
                    f"Step uses '{use['name']}', which is not exactly one of the "
                    "ingredients"
                )
            index = matches[0]
            amount = use.get("amount")
            if amount is not None:
                amount = normalize_amount(amount, given[index].get("unit"))[0]
            uses.append({"name": ingredients[index]["name"], "amount": amount})
        if uses:
            built["uses"] = uses
        return built

    @callback
    def async_delete_recipe(self, recipe_id: str) -> None:
        """Delete a recipe, past meals keep its name."""
        recipe = self.recipes.get(recipe_id)
        if recipe is None:
            raise HomeAssistantError(f"Unknown recipe: {recipe_id}")
        today = self.today().isoformat()
        planned = sorted(
            key
            for key, day in self.days.items()
            if day.get("recipe_id") == recipe_id
            and day["status"] == STATUS_PLANNED
            and key >= today
        )
        if planned or any(meal["recipe_id"] == recipe_id for meal in self.adhoc):
            when = ", ".join(planned) or "spontan"
            raise HomeAssistantError(
                f"{recipe['name']} is still planned ({when}), change the plan first"
            )
        for day in self.days.values():
            if day.get("recipe_id") == recipe_id:
                day["title"] = recipe["name"]
                day["recipe_id"] = None
        del self.recipes[recipe_id]
        self._rebuild_shopping()
        self._async_changed()

    def _known_store(self, store: str | None) -> str:
        """Return a valid store ID, accepting IDs and names."""
        stores = self.settings.stores
        if store:
            wanted = slugify(store)
            if wanted in stores:
                return wanted
        return next(iter(stores))

    def _build_day(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Turn a day from a caller into a stored day."""
        if entry.get("recipe"):
            recipe_id = self._store_recipe(entry["recipe"])
        elif recipe_id := entry.get("recipe_id"):
            if recipe_id not in self.recipes:
                raise HomeAssistantError(f"Unknown recipe: {recipe_id}")
        elif not entry.get("title"):
            raise HomeAssistantError(
                f"{entry['date']}: needs one of recipe, recipe_id or title"
            )
        recipe = self.recipes.get(recipe_id) if recipe_id else None
        return {
            "date": parse_date(entry["date"]).isoformat(),
            "recipe_id": recipe_id,
            "title": entry.get("title") if recipe is None else None,
            "servings": entry.get("servings")
            or (recipe["servings"] if recipe else None),
            "note": entry.get("note", ""),
            "offers": entry.get("offers", []),
            "status": STATUS_PLANNED,
            "rating": None,
            "comment": None,
        }

    @callback
    def async_apply_plan(
        self, entries: list[dict[str, Any]], replace: bool = True
    ) -> dict[str, Any]:
        """Write several days, replacing the rest of the weeks they belong to."""
        dates = [parse_date(entry["date"]).isoformat() for entry in entries]
        if len(set(dates)) != len(dates):
            raise HomeAssistantError("Every date may appear only once")
        # Build first, so a broken day leaves the existing plan untouched.
        previous = dict(self.recipes)
        try:
            built = [self._build_day(entry) for entry in entries]
        except HomeAssistantError:
            self.recipes = previous
            raise

        if replace:
            for key in {self._monday(value) for value in dates}:
                monday = date.fromisoformat(key)
                for offset in range(7):
                    day_key = (monday + timedelta(days=offset)).isoformat()
                    day = self.days.get(day_key)
                    if day and day["status"] == STATUS_PLANNED and day_key not in dates:
                        del self.days[day_key]

        kept = []
        for day in built:
            existing = self.days.get(day["date"])
            if existing and existing["status"] != STATUS_PLANNED:
                kept.append(day["date"])
                continue
            self.days[day["date"]] = day

        self._rebuild_shopping()
        self._async_changed()
        return {
            "planned_days": [day["date"] for day in built if day["date"] not in kept],
            "kept_already_cooked": kept,
            "shopping": self._shopping_counts(),
        }

    @staticmethod
    def _monday(value: str) -> str:
        """Return the Monday of the week of a date."""
        when = date.fromisoformat(value)
        return (when - timedelta(days=when.weekday())).isoformat()

    @callback
    def async_clear_day(self, when: date) -> None:
        """Remove a planned day."""
        if self.days.pop(when.isoformat(), None) is None:
            raise HomeAssistantError(f"Nothing planned on {when}")
        self._end_cooking(day_key=when.isoformat())
        self._rebuild_shopping()
        self._async_changed()

    @callback
    def async_swap_days(self, first: date, second: date) -> None:
        """Swap two days, one of them may be empty."""
        first_key, second_key = first.isoformat(), second.isoformat()
        first_day = self.days.pop(first_key, None)
        second_day = self.days.pop(second_key, None)
        if first_day is None and second_day is None:
            raise HomeAssistantError("Both days are empty")
        today = self.today().isoformat()
        for day, key in ((first_day, second_key), (second_day, first_key)):
            if day is not None:
                moved = {**day, "date": key}
                if key >= today:
                    moved.pop("consumed", None)
                self.days[key] = moved
        if self.cooking and self.cooking.get("date") in (first_key, second_key):
            self.cooking["date"] = (
                second_key if self.cooking["date"] == first_key else first_key
            )
        self._rebuild_shopping()
        self._async_changed()

    @callback
    def async_mark_cooked(
        self,
        when: date,
        status: str = STATUS_COOKED,
        rating: int | None = None,
        comment: str | None = None,
        servings: int | None = None,
    ) -> dict[str, Any]:
        """Record what happened to a meal and use up the ingredients once."""
        day = self.days.get(when.isoformat())
        if day is None:
            raise HomeAssistantError(f"Nothing planned on {when}")
        used: list[str] = []
        if (
            status == STATUS_COOKED
            and day["status"] != STATUS_COOKED
            and not day.get("consumed")
        ):
            used = self._consume_inventory(day, servings)
            day["consumed"] = True
        day["status"] = status
        self._end_cooking(day_key=when.isoformat())
        if servings:
            day["servings"] = servings
        if rating is not None:
            day["rating"] = rating
        if comment is not None:
            day["comment"] = comment
        self._rebuild_shopping()
        self._async_changed()
        return {"status": status, "taken_from_inventory": used}

    def _consume_inventory(
        self, day: dict[str, Any], servings: int | None = None
    ) -> list[str]:
        """Take the ingredients of a cooked meal out of the inventory."""
        recipe = self._meal_recipe(day)
        if recipe is None:
            return []
        factor = (servings or day["servings"] or recipe["servings"]) / recipe["servings"]
        used = []
        for ingredient in recipe["ingredients"]:
            if ingredient["amount"] is None:
                continue
            remaining = ingredient["amount"] * factor
            # What was bought for the plan is used first, then what was at home.
            store, _ = self._buy_store(day, ingredient)
            base = f"{name_key(ingredient['name'])}|{ingredient['unit'] or ''}|{store}"
            covered = min(remaining, self.bought.get(base, 0))
            if covered > EPSILON:
                self.bought[base] = round(self.bought[base] - covered, 3)
                remaining -= covered
            if remaining <= EPSILON:
                continue
            matches = sorted(
                (
                    item
                    for item in self.inventory
                    if product_key(item["name"]) == product_key(ingredient["name"])
                    and item["unit"] == ingredient["unit"]
                    and item["amount"] is not None
                ),
                key=lambda item: item["best_before"] or "9999",
            )
            for item in matches:
                taken = min(item["amount"], remaining)
                item["amount"] = round(item["amount"] - taken, 3)
                remaining -= taken
                used.append(f"{format_amount(taken, item['unit'])} {item['name']}")
                if item["amount"] <= EPSILON:
                    self.inventory.remove(item)
                if remaining <= EPSILON:
                    break
        return used

    # --- Cooking session ---

    def cooking_view(self) -> dict[str, Any] | None:
        """Return the running session, if its meal still exists."""
        session = self.cooking
        if session is None:
            return None
        recipe = None
        if session.get("adhoc_id"):
            for meal in self.adhoc:
                if meal["id"] == session["adhoc_id"]:
                    recipe = self.recipes.get(meal["recipe_id"])
        elif day := self.days.get(session.get("date") or ""):
            if day["status"] == STATUS_PLANNED:
                recipe = self._meal_recipe(day)
        if recipe is None:
            return None
        return {
            **session,
            "title": recipe["name"],
            "step_count": len(recipe["steps"]),
        }

    @callback
    def async_set_cooking(self, session: dict[str, Any] | None) -> None:
        """Remember where cooking stands, or end the session."""
        self.cooking = (
            {**session, "updated_at": dt_util.utcnow().isoformat()} if session else None
        )
        self._arm_timer()
        self._async_changed()

    def _end_cooking(
        self, day_key: str | None = None, adhoc_id: str | None = None
    ) -> None:
        """End the session when the meal it belongs to is done or gone."""
        if self.cooking and (
            (day_key and self.cooking.get("date") == day_key)
            or (adhoc_id and self.cooking.get("adhoc_id") == adhoc_id)
        ):
            self.cooking = None
            self._arm_timer()

    @callback
    def async_cancel_timer(self) -> None:
        """Stop waiting for the running timer."""
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    def _arm_timer(self) -> None:
        """Announce the end of the timer, the app may be closed by then."""
        self.async_cancel_timer()
        ends_at = self.cooking.get("timer_ends_at") if self.cooking else None
        if not ends_at:
            return
        when = dt_util.utc_from_timestamp(ends_at / 1000)
        if when <= dt_util.utcnow():
            return

        @callback
        def _finished(_: datetime) -> None:
            self._cancel_timer = None
            view = self.cooking_view()
            self.hass.bus.async_fire(
                EVENT_TIMER_FINISHED, {"title": view["title"] if view else None}
            )

        self._cancel_timer = async_track_point_in_utc_time(self.hass, _finished, when)

    # --- Ad hoc meals ---

    def adhoc_view(self, meal: dict[str, Any]) -> dict[str, Any]:
        """Return an ad hoc meal with its recipe, ready for display."""
        recipe = self.recipes[meal["recipe_id"]]
        return {
            **meal,
            "title": recipe["name"],
            "minutes": recipe["minutes"],
            "rice": recipe["rice"],
            "recipe": recipe,
        }

    @callback
    def async_add_adhoc(
        self,
        recipe_id: str | None = None,
        recipe: dict[str, Any] | None = None,
        servings: int | None = None,
        shop: bool = True,
    ) -> dict[str, Any]:
        """Add a meal outside the plan, its ingredients join the shopping lists."""
        if recipe:
            recipe_id = self._store_recipe(recipe)
        if not recipe_id or recipe_id not in self.recipes:
            raise HomeAssistantError(f"Unknown recipe: {recipe_id}")
        meal = {
            "id": ulid_now(),
            "recipe_id": recipe_id,
            "servings": servings or self.recipes[recipe_id]["servings"],
            "shop": shop,
            "created_at": dt_util.utcnow().isoformat(),
        }
        self.adhoc.append(meal)
        self._rebuild_shopping()
        self._async_changed()
        return self.adhoc_view(meal)

    def _find_adhoc(self, meal_id: str) -> dict[str, Any]:
        """Return an ad hoc meal."""
        for meal in self.adhoc:
            if meal["id"] == meal_id:
                return meal
        raise HomeAssistantError(f"Unknown ad hoc meal: {meal_id}")

    @callback
    def async_remove_adhoc(self, meal_id: str) -> None:
        """Drop an ad hoc meal and what it still needed."""
        self.adhoc.remove(self._find_adhoc(meal_id))
        self._end_cooking(adhoc_id=meal_id)
        self._rebuild_shopping()
        self._async_changed()

    @callback
    def async_cook_adhoc(
        self,
        meal_id: str,
        rating: int | None = None,
        comment: str | None = None,
        servings: int | None = None,
    ) -> dict[str, Any]:
        """Record an ad hoc meal as cooked and use up the ingredients."""
        meal = self._find_adhoc(meal_id)
        used = self._consume_inventory(meal, servings)
        self.adhoc.remove(meal)
        self._end_cooking(adhoc_id=meal_id)
        self.cook_log.append(
            {
                "date": self.today().isoformat(),
                "recipe_id": meal["recipe_id"],
                "title": self.recipes[meal["recipe_id"]]["name"],
                "servings": servings or meal["servings"],
                "status": STATUS_COOKED,
                "rating": rating,
                "comment": comment,
                "note": "",
            }
        )
        self._rebuild_shopping()
        self._async_changed()
        return {"status": STATUS_COOKED, "taken_from_inventory": used}

    # --- Shopping ---

    def sections(self, store: str) -> list[str]:
        """Return the sections of a store in walking order."""
        return self.store_sections.get(store, DEFAULT_SECTIONS)

    def _buy_on(self, meal: date, fresh: bool, today: date) -> str | None:
        """Return when an ingredient should be bought, None means the next trip."""
        if not fresh:
            return None
        trip = meal - timedelta(days=(meal.weekday() - self.settings.fresh_weekday) % 7)
        return trip.isoformat() if today <= trip < meal else None

    def _rebuild_shopping(self) -> None:
        """Derive the shopping lists from plan, inventory and what was bought."""
        today = self.today()
        stock: dict[tuple[str, str | None], float] = {}
        maybe_home: set[str] = set()
        for item in self.inventory:
            if item["amount"] is None:
                maybe_home.add(product_key(item["name"]))
            else:
                key = (product_key(item["name"]), item["unit"])
                stock[key] = stock.get(key, 0) + item["amount"]

        rows: dict[tuple[str, str | None], dict[str, Any]] = {}
        # What was bought for the plan covers its meals before anything at home does.
        earmarked = dict(self.bought)
        # Ad hoc meals come first, they are cooked before anything planned.
        for meal in self.adhoc:
            recipe = self.recipes.get(meal["recipe_id"])
            if not recipe or not meal["shop"]:
                continue
            factor = meal["servings"] / recipe["servings"]
            now = {"date": today.isoformat(), "offers": []}
            for ingredient in recipe["ingredients"]:
                if not ingredient["staple"]:
                    self._add_need(
                        rows, now, recipe, ingredient, factor, stock, maybe_home, today,
                        earmarked,
                    )
        for key in sorted(self.days):
            day = self.days[key]
            recipe = self._meal_recipe(day)
            if key < today.isoformat() or day["status"] != STATUS_PLANNED or not recipe:
                continue
            factor = (day["servings"] or recipe["servings"]) / recipe["servings"]
            for ingredient in recipe["ingredients"]:
                if not ingredient["staple"]:
                    self._add_need(
                        rows, day, recipe, ingredient, factor, stock, maybe_home, today,
                        earmarked,
                    )

        needs: dict[str, float] = {}
        for row in rows.values():
            needs[row["base"]] = needs.get(row["base"], 0) + row["qty"]
        self.bought = {
            base: min(value, needs[base])
            for base, value in self.bought.items()
            if base in needs and value > EPSILON
        }
        self.hidden = {
            base: min(value, needs[base])
            for base, value in self.hidden.items()
            if base in needs and value > EPSILON
        }

        cutoff = (
            dt_util.utcnow() - timedelta(days=MANUAL_DONE_RETENTION_DAYS)
        ).isoformat()
        self.manual = [
            item
            for item in self.manual
            if not (item["done"] and item["done_at"] and item["done_at"] < cutoff)
        ]
        self.purchases = [item for item in self.purchases if item["at"] >= cutoff]
        self.shopping = sorted(
            self._merge([*self._allocate(rows), *self.manual]),
            key=self._sort_key,
        )

    def _add_need(
        self,
        rows: dict[tuple[str, str | None], dict[str, Any]],
        day: dict[str, Any],
        recipe: dict[str, Any],
        ingredient: dict[str, Any],
        factor: float,
        stock: dict[tuple[str, str | None], float],
        maybe_home: set[str],
        today: date,
        earmarked: dict[str, float],
    ) -> None:
        """Add what one ingredient of one meal still needs to the rows."""
        name = name_key(ingredient["name"])
        product = product_key(ingredient["name"])
        amount = ingredient["amount"]
        unit = ingredient["unit"]
        store, offer = self._buy_store(day, ingredient)
        base = f"{name}|{unit or ''}|{store}"
        from_stock = 0.0
        if amount is not None:
            amount = round(amount * factor, 3)
            bought = min(amount, earmarked.get(base, 0))
            earmarked[base] = earmarked.get(base, 0) - bought
            from_stock = min(amount - bought, stock.get((product, unit), 0))
            stock[(product, unit)] = stock.get((product, unit), 0) - from_stock
            amount = round(amount - from_stock, 3)
            if amount <= EPSILON:
                return
        elif any(key[0] == product and value > EPSILON for key, value in stock.items()):
            return
        other_unit = any(
            key[0] == product and key[1] != unit and value > EPSILON
            for key, value in stock.items()
        )

        buy_on = self._buy_on(
            date.fromisoformat(day["date"]), ingredient["fresh"], today
        )
        row = rows.setdefault(
            (base, buy_on),
            {
                "id": sha1(f"{base}|{buy_on}".encode()).hexdigest()[:16],
                "base": base,
                "source": "plan",
                "name": ingredient["name"],
                "amount": None,
                "unit": unit,
                "qty": 0.0,
                "store": store,
                "section": ingredient["section"],
                "buy_on": buy_on,
                "offer": None,
                "for": [],
                "from_stock": 0.0,
                "maybe_home": product in maybe_home or other_unit,
                "done": False,
                "uses": [],
                "pack": None,
                "location": self._location_for(
                    ingredient["section"], ingredient["fresh"]
                ),
            },
        )
        row["pack"] = row["pack"] or ingredient.get("pack")
        row["qty"] = round(row["qty"] + (amount if amount is not None else 1), 3)
        if amount is not None:
            row["amount"] = row["qty"]
        row["from_stock"] = round(row["from_stock"] + from_stock, 3)
        row["offer"] = row["offer"] or offer
        if recipe["name"] not in row["for"]:
            row["for"].append(recipe["name"])
        row["uses"].append(
            {"title": recipe["name"], "date": day["date"], "amount": amount}
        )

    def _buy_store(
        self, day: dict[str, Any], ingredient: dict[str, Any]
    ) -> tuple[str, str | None]:
        """Return where an ingredient is bought for a meal, and the offer if any."""
        name = name_key(ingredient["name"])
        for candidate in day.get("offers", []):
            wanted = name_key(candidate["item"])
            if wanted in name or name in wanted:
                store = self._known_store(candidate.get("store") or ingredient["store"])
                return store, candidate.get("label") or "Angebot"
        return ingredient["store"], None

    def _allocate(
        self, rows: dict[tuple[str, str | None], dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Apply what was already bought or removed, earliest trip first."""
        hidden = dict(self.hidden)
        bought = dict(self.bought)
        result = []
        for row in sorted(rows.values(), key=lambda row: row["buy_on"] or ""):
            base = row["base"]
            skipped = min(hidden.get(base, 0), row["qty"])
            hidden[base] = hidden.get(base, 0) - skipped
            qty = round(row["qty"] - skipped, 3)
            if qty <= EPSILON:
                continue
            covered = min(bought.get(base, 0), qty)
            bought[base] = bought.get(base, 0) - covered
            if qty - covered <= EPSILON:
                row["done"] = True
            else:
                qty = round(qty - covered, 3)
            row["qty"] = qty
            if row["amount"] is not None:
                row["amount"] = (
                    float(ceil(qty - EPSILON)) if row["unit"] in BOUGHT_WHOLE else qty
                )
            result.append(row)
        return result

    @staticmethod
    def _amount_text(parts: list[dict[str, Any]]) -> str:
        """Add up amounts per unit, like '650 g' or '250 g + 1 Packung'."""
        totals: dict[str | None, float | None] = {}
        for part in parts:
            unit, amount = part["unit"], part["amount"]
            if amount is None:
                totals.setdefault(unit, None)
            else:
                totals[unit] = round((totals.get(unit) or 0) + amount, 3)
        texts = [format_amount(amount, unit) for unit, amount in totals.items()]
        return " + ".join(text for text in texts if text)

    @staticmethod
    def _location_for(section: str, fresh: bool) -> str:
        """Guess where something bought goes."""
        if section == "Tiefkühl":
            return "Tiefkühler"
        if fresh or section in ("Kühlregal", "Käse", "Fleisch und Fisch"):
            return "Kühlschrank"
        return "Vorrat"

    @staticmethod
    def _packs(
        need: float, unit: str | None, pack: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Round a need up to whole packs, if the pack size is known."""
        if not pack or pack.get("unit") != unit or not pack.get("amount"):
            return None
        count = max(1, ceil(need / pack["amount"] - EPSILON))
        size = format_amount(pack["amount"], unit)
        label = pack.get("label") or ""
        return {
            "amount": round(count * pack["amount"], 3),
            "text": (f"{count} × " if count > 1 else "")
            + size
            + (f" ({label})" if label else ""),
            "price": round(count * pack["price"], 2)
            if pack.get("price") is not None
            else None,
        }

    def _merge(self, parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Show every product once per store, whatever recipes and trips need it."""
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for part in parts:
            groups.setdefault((product_key(part["name"]), part["store"]), []).append(
                part
            )
        rows = []
        for key, members in groups.items():
            waiting = [part for part in members if not part["done"]]
            if waiting:
                trip = min(part["buy_on"] or "" for part in waiting)
                due = [part for part in waiting if (part["buy_on"] or "") == trip]
            else:
                trip, due = "", members
            later: dict[str, list[dict[str, Any]]] = {}
            for part in waiting:
                if part not in due:
                    later.setdefault(part["buy_on"], []).append(part)
            plan = [part for part in due if part["source"] == "plan"]
            units = {part["unit"] for part in due}
            single = len(units) == 1 and all(part["amount"] is not None for part in due)
            # The recipe's name for the product beats an own entry's spelling.
            first = plan[0] if plan else due[0]
            amount = round(sum(part["amount"] for part in due), 3) if single else None
            pack = next((part["pack"] for part in plan if part.get("pack")), None)
            packs = self._packs(amount, first["unit"], pack) if amount else None
            leftover = round(packs["amount"] - amount, 3) if packs else 0.0
            row_id = (
                due[0]["id"]
                if len(members) == 1
                else sha1("|".join(key).encode()).hexdigest()[:16]
            )
            stored = [p for p in self.purchases if p["row"] == row_id]
            rows.append(
                {
                    "id": row_id,
                    "source": "plan"
                    if all(part["source"] == "plan" for part in members)
                    else "manual"
                    if all(part["source"] == "manual" for part in members)
                    else "mixed",
                    "name": first["name"],
                    "amount": amount,
                    "unit": first["unit"] if single else None,
                    "amount_text": packs["text"] if packs else self._amount_text(due),
                    "need_text": self._amount_text(due) if packs else None,
                    "leftover": leftover,
                    "leftover_text": format_amount(leftover, first["unit"])
                    if leftover > EPSILON
                    else None,
                    "price": packs["price"] if packs and waiting else None,
                    "stored": {
                        "amount": format_amount(
                            sum(p["amount"] for p in stored), stored[0]["unit"]
                        ),
                        "location": stored[0]["location"],
                    }
                    if stored
                    else None,
                    "qty": round(sum(part.get("qty", 0) for part in plan), 3),
                    "store": first["store"],
                    "section": first["section"],
                    "location": first.get("location"),
                    "buy_on": trip or None,
                    "later": [
                        {"buy_on": buy_on, "amount": self._amount_text(items)}
                        for buy_on, items in sorted(later.items())
                    ],
                    "offer": next(
                        (part["offer"] for part in members if part["offer"]), None
                    ),
                    "for": list(
                        dict.fromkeys(name for part in members for name in part["for"])
                    ),
                    "uses": sorted(
                        (use for part in members for use in part.get("uses", [])),
                        key=lambda use: use["date"],
                    ),
                    "from_stock": round(sum(part["from_stock"] for part in plan), 3),
                    "maybe_home": any(part["maybe_home"] for part in due),
                    "done": not waiting,
                    "part_ids": [part["id"] for part in members],
                    "members": [
                        {
                            "id": part["id"],
                            "source": part["source"],
                            "base": part.get("base"),
                            "qty": part.get("qty"),
                        }
                        for part in due
                    ],
                }
            )
        return rows

    def _sort_key(self, item: dict[str, Any]) -> tuple[Any, ...]:
        """Sort by store, trip and walking order."""
        sections = self.sections(item["store"])
        section = item["section"]
        return (
            item["store"],
            item["buy_on"] or "",
            sections.index(section) if section in sections else len(sections),
            name_key(item["name"]),
        )

    def shopping_estimates(self) -> dict[str, dict[str, Any]]:
        """Return per store what the open items cost, as far as prices are known."""
        result = {}
        for store in self.settings.stores:
            open_items = [
                item for item in self.shopping if item["store"] == store and not item["done"]
            ]
            priced = [item["price"] for item in open_items if item["price"] is not None]
            result[store] = {
                "total": round(sum(priced), 2) if priced else None,
                "priced": len(priced),
                "open": len(open_items),
            }
        return result

    def _shopping_counts(self) -> dict[str, int]:
        """Return the number of open items per store."""
        return {
            store: sum(
                1 for item in self.shopping if item["store"] == store and not item["done"]
            )
            for store in self.settings.stores
        }

    def _known_section(self, name: str) -> str:
        """Guess a section from the recipes that use an ingredient."""
        wanted = name_key(name)
        for recipe in self.recipes.values():
            for ingredient in recipe["ingredients"]:
                if name_key(ingredient["name"]) == wanted:
                    return ingredient["section"]
        return FALLBACK_SECTION

    @callback
    def async_add_shopping_item(
        self,
        name: str,
        store: str | None = None,
        amount: float | None = None,
        unit: str | None = None,
        section: str | None = None,
        buy_on: str | None = None,
    ) -> dict[str, Any]:
        """Add an item that does not come from the plan."""
        amount, unit = normalize_amount(amount, unit)
        item = {
            "id": ulid_now(),
            "source": "manual",
            "name": name,
            "amount": amount,
            "unit": unit,
            "store": self._known_store(store),
            "section": section or self._known_section(name),
            "buy_on": buy_on,
            "offer": None,
            "for": [],
            "from_stock": 0.0,
            "maybe_home": False,
            "done": False,
            "done_at": None,
        }
        self.manual.append(item)
        self._rebuild_shopping()
        self._async_changed()
        # It may have joined a row of the same product.
        return self._find_shopping(item["id"])

    def _find_shopping(self, item_id: str) -> dict[str, Any]:
        """Return a shopping row, also by the ID of one of its parts."""
        for item in self.shopping:
            if item["id"] == item_id:
                return item
        for item in self.shopping:
            if item_id in item["part_ids"]:
                return item
        raise HomeAssistantError(f"Unknown shopping item: {item_id}")

    def _find_manual(self, item_id: str) -> dict[str, Any] | None:
        """Return an item someone added themselves."""
        return next((item for item in self.manual if item["id"] == item_id), None)

    @callback
    def async_set_shopping_done(self, item_id: str, done: bool) -> None:
        """Tick or untick a row; what is left over from whole packs goes home."""
        item = self._find_shopping(item_id)
        if item["done"] == done:
            return
        now = dt_util.utcnow().isoformat()
        for member in item["members"]:
            if member["source"] == "manual":
                if manual := self._find_manual(member["id"]):
                    manual["done"] = done
                    manual["done_at"] = now if done else None
            else:
                # Bought for the plan stays the plan's until the meal is cooked.
                current = self.bought.get(member["base"], 0)
                change = member["qty"] if done else -member["qty"]
                self.bought[member["base"]] = max(0, round(current + change, 3))
        if done and item["leftover"] > EPSILON:
            location = item["location"] or DEFAULT_LOCATION
            self._stock_change(item["name"], item["unit"], item["leftover"], location)
            self.purchases.append(
                {
                    "id": ulid_now(),
                    "row": item["id"],
                    "name": item["name"],
                    "unit": item["unit"],
                    "amount": item["leftover"],
                    "location": location,
                    "at": now,
                }
            )
        if not done:
            for purchase in [p for p in self.purchases if p["row"] == item["id"]]:
                self._stock_change(purchase["name"], purchase["unit"], -purchase["amount"])
                self.purchases.remove(purchase)
        self._rebuild_shopping()
        self._async_changed()

    def _stock_change(
        self, name: str, unit: str | None, amount: float, location: str | None = None
    ) -> None:
        """Add to or take from the inventory, by product."""
        matches = [
            item
            for item in self.inventory
            if product_key(item["name"]) == product_key(name)
            and item["unit"] == unit
            and item["amount"] is not None
        ]
        now = dt_util.utcnow().isoformat()
        if amount > 0:
            target = next(
                (item for item in matches if item["location"] == location),
                matches[0] if matches else None,
            )
            if target is None:
                self.inventory.append(
                    {
                        "id": ulid_now(),
                        "name": name,
                        "amount": round(amount, 3),
                        "unit": unit,
                        "location": location or DEFAULT_LOCATION,
                        "best_before": None,
                        "updated_at": now,
                    }
                )
            else:
                target["amount"] = round(target["amount"] + amount, 3)
                target["updated_at"] = now
            return
        remaining = -amount
        for item in matches:
            taken = min(item["amount"], remaining)
            item["amount"] = round(item["amount"] - taken, 3)
            item["updated_at"] = now
            remaining -= taken
            if item["amount"] <= EPSILON:
                self.inventory.remove(item)
            if remaining <= EPSILON:
                break

    @callback
    def async_update_manual_item(
        self, item_id: str, name: str | None, buy_on: str | None
    ) -> None:
        """Change an item that does not come from the plan."""
        item = self._find_shopping(item_id)
        if item["source"] != "manual" or len(item["members"]) != 1:
            return
        manual = self._find_manual(item["members"][0]["id"])
        if manual is None:
            return
        if name:
            manual["name"] = name
        manual["buy_on"] = buy_on
        self._rebuild_shopping()
        self._async_changed()

    @callback
    def async_remove_shopping_items(self, item_ids: list[str]) -> None:
        """Remove shopping rows, plan parts stay away until the need grows."""
        for item in [self._find_shopping(item_id) for item_id in item_ids]:
            for member in item["members"]:
                if member["source"] == "manual":
                    if manual := self._find_manual(member["id"]):
                        self.manual.remove(manual)
                    continue
                base = member["base"]
                if item["done"]:
                    self.bought[base] = max(0, self.bought.get(base, 0) - member["qty"])
                self.hidden[base] = round(self.hidden.get(base, 0) + member["qty"], 3)
        self._rebuild_shopping()
        self._async_changed()

    @callback
    def async_set_store_sections(self, store: str, sections: list[str]) -> None:
        """Set the walking order of a store."""
        if store not in self.settings.stores:
            raise HomeAssistantError(f"Unknown store: {store}")
        self.store_sections[store] = sections
        self._rebuild_shopping()
        self._async_changed()

    # --- Inventory ---

    def _find_inventory(
        self, item_id: str | None, name: str | None, location: str | None
    ) -> dict[str, Any] | None:
        """Find an inventory item by ID, or by name within a location."""
        for item in self.inventory:
            if item_id:
                if item["id"] == item_id:
                    return item
            elif (
                name
                and name_key(item["name"]) == name_key(name)
                and (location is None or item["location"] == location)
            ):
                return item
        return None

    def _update_inventory(self, change: dict[str, Any]) -> str | None:
        """Apply one inventory change and return the ID of the item left."""
        item_id = change.get("id")
        name = change.get("name")
        location = change.get("location")
        if not item_id and not name:
            raise HomeAssistantError("An inventory item needs an id or a name")
        if location is not None and location not in LOCATIONS:
            raise HomeAssistantError(f"Location must be one of {LOCATIONS}")
        item = self._find_inventory(item_id, name, location)
        if item_id and item is None:
            raise HomeAssistantError(f"Unknown inventory item: {item_id}")

        amount, unit = normalize_amount(
            change.get("amount"),
            change.get("unit") or (item["unit"] if item else None),
        )
        if change.get("remove") or (amount is not None and amount <= 0):
            if item:
                self.inventory.remove(item)
            return None

        now = dt_util.utcnow().isoformat()
        if item is None:
            item = {
                "id": ulid_now(),
                "name": name,
                "amount": amount,
                "unit": unit,
                "location": location or DEFAULT_LOCATION,
                "best_before": None,
                "updated_at": now,
            }
            self.inventory.append(item)
        else:
            if name:
                item["name"] = name
            if "amount" in change:
                item["amount"] = amount
                item["unit"] = unit
            if location:
                item["location"] = location
            item["updated_at"] = now
        if "best_before" in change:
            best_before = change["best_before"]
            item["best_before"] = (
                parse_date(best_before).isoformat() if best_before else None
            )
        return item["id"]

    @callback
    def async_update_inventory(self, changes: list[dict[str, Any]]) -> None:
        """Apply inventory changes."""
        for change in changes:
            self._update_inventory(change)
        self._rebuild_shopping()
        self._async_changed()

    @callback
    def async_record_audit(
        self,
        items: list[dict[str, Any]] | None = None,
        location: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Record a finished count, optionally replacing what was known."""
        kept = {
            item_id
            for change in items or []
            if (item_id := self._update_inventory(change))
        }
        removed = 0
        if replace:
            for item in list(self.inventory):
                if item["id"] not in kept and location in (None, item["location"]):
                    self.inventory.remove(item)
                    removed += 1
        self.audit = {
            "last_at": dt_util.utcnow().isoformat(),
            "counted": len(self.inventory),
        }
        self._rebuild_shopping()
        self._async_changed()
        return {"counted": len(self.inventory), "removed": removed}

    def sorted_inventory(self) -> list[dict[str, Any]]:
        """Return the inventory, whatever expires first on top."""
        return sorted(
            self.inventory,
            key=lambda item: (item["best_before"] or "9999", name_key(item["name"])),
        )

    def expiring(self) -> list[dict[str, Any]]:
        """Return what expires soon or has expired."""
        limit = (self.today() + timedelta(days=EXPIRING_DAYS)).isoformat()
        return [
            item
            for item in self.sorted_inventory()
            if item["best_before"] and item["best_before"] <= limit
        ]

    def days_since_audit(self) -> int | None:
        """Return the days since the last count, None if there never was one."""
        if not self.audit["last_at"]:
            return None
        last = dt_util.parse_datetime(self.audit["last_at"], raise_on_error=True)
        return (dt_util.utcnow() - last).days

    def audit_due(self) -> bool:
        """Return if a count is due."""
        since = self.days_since_audit()
        return since is None or since >= self.settings.audit_interval_days

    # --- Preferences and views ---

    @callback
    def async_set_preferences(self, text: str) -> None:
        """Store what the planner should keep in mind."""
        self.preferences = text
        self._async_changed()

    @callback
    def async_set_appliances(self, appliances: list[dict[str, Any]]) -> None:
        """Replace the kitchen appliances of the household."""
        kept: dict[str, dict[str, Any]] = {}
        for appliance in appliances:
            name = " ".join(appliance["name"].split())
            if name:
                kept.setdefault(
                    name_key(name),
                    {"name": name, "note": (appliance.get("note") or "").strip()},
                )
        self.appliances = list(kept.values())
        self._async_changed()

    def missing_appliances(self, recipe_ids: list[str]) -> list[str]:
        """Return appliances recipes need that the household does not list."""
        if not self.appliances:
            return []
        have = {name_key(item["name"]) for item in self.appliances}
        missing: list[str] = []
        for recipe_id in recipe_ids:
            recipe = self.recipes.get(recipe_id) or {}
            for name in recipe.get("appliances", []):
                if name_key(name) not in have and name not in missing:
                    missing.append(name)
        return missing

    def audit_view(self) -> dict[str, Any]:
        """Return the state of the counts."""
        return {
            **self.audit,
            "days_since": self.days_since_audit(),
            "interval_days": self.settings.audit_interval_days,
            "due": self.audit_due(),
        }

    def stores_view(self) -> list[dict[str, Any]]:
        """Return the stores with their walking order."""
        return [
            {"id": store, "name": name, "sections": self.sections(store)}
            for store, name in self.settings.stores.items()
        ]

    def snapshot(self) -> dict[str, Any]:
        """Return everything the panel shows."""
        today = self.today()
        return {
            "today": today.isoformat(),
            "days": self.days_between(
                today - timedelta(days=1), today + timedelta(days=PLAN_HORIZON_DAYS)
            ),
            "next_plan_day": self.next_plan_day().isoformat(),
            "plan_missing": self.plan_missing(),
            "plan_weekdays": self.settings.plan_weekdays,
            "stores": self.stores_view(),
            "shopping": self.shopping,
            "shopping_estimates": self.shopping_estimates(),
            "inventory": self.sorted_inventory(),
            "expiring": self.expiring(),
            "locations": LOCATIONS,
            "audit": self.audit_view(),
            "adhoc": [self.adhoc_view(meal) for meal in self.adhoc],
            "cooking": self.cooking_view(),
            "appliances": self.appliances,
            "recipes": [
                {
                    **self.recipes[item["id"]],
                    **item,
                    **self.recipe_availability(self.recipes[item["id"]]),
                }
                for item in sorted(
                    self._recipe_stats(), key=lambda item: name_key(item["name"])
                )
            ],
        }

    def recipe_availability(
        self, recipe: dict[str, Any], servings: int | None = None
    ) -> dict[str, Any]:
        """Compare a recipe with the inventory."""
        factor = (servings or recipe["servings"]) / recipe["servings"]
        expiring = {product_key(item["name"]) for item in self.expiring()}
        stock_per_ingredient = []
        missing = []
        missing_names = []
        maybe = []
        uses_expiring = []
        for ingredient in recipe["ingredients"]:
            key = product_key(ingredient["name"])
            stock = [item for item in self.inventory if product_key(item["name"]) == key]
            same_unit = [
                item
                for item in stock
                if item["unit"] == ingredient["unit"] and item["amount"] is not None
            ]
            have = sum(item["amount"] for item in same_unit)
            optional = ingredient["staple"] or "optional" in key
            stock_per_ingredient.append(
                {
                    "have": have,
                    "present": bool(same_unit),
                    "maybe": bool(stock) and not same_unit,
                    "optional": optional,
                }
            )
            if stock and key in expiring:
                uses_expiring.append(ingredient["name"])
            if optional:
                continue
            need = ingredient["amount"]
            need = None if need is None else need * factor
            if stock and not same_unit:
                maybe.append(ingredient["name"])
            elif not same_unit or (need is not None and have < need - EPSILON):
                still = None if need is None else need - have
                amount = format_amount(still, ingredient["unit"])
                missing.append(
                    f"{amount} {ingredient['name']}" if amount else ingredient["name"]
                )
                missing_names.append(ingredient["name"])
        return {
            "stock": stock_per_ingredient,
            "missing": missing,
            "missing_names": missing_names,
            "maybe": maybe,
            "uses_expiring": uses_expiring,
        }

    def what_can_i_cook(
        self, max_missing: int = 3, servings: int | None = None
    ) -> dict[str, Any]:
        """Rank the stored recipes by how well they fit what is at home."""
        options = []
        for stats in self._recipe_stats():
            availability = self.recipe_availability(
                self.recipes[stats["id"]], servings
            )
            if len(availability["missing"]) <= max_missing:
                options.append(
                    {
                        **stats,
                        "servings": servings or self.recipes[stats["id"]]["servings"],
                        "missing": availability["missing"],
                        "maybe_at_home": availability["maybe"],
                        "uses_expiring": availability["uses_expiring"],
                    }
                )
        options.sort(
            key=lambda item: (
                item["average_rating"] is not None and item["average_rating"] < 1.5,
                len(item["missing"]),
                -len(item["uses_expiring"]),
                item["last_cooked"] or "",
            )
        )
        return {
            "can_cook_now": [item for item in options if not item["missing"]],
            "needs_a_little": [item for item in options if item["missing"]],
            "inventory": self.sorted_inventory(),
            "expiring_soon": self.expiring(),
            "audit": self.audit_view(),
        }

    def _recipe_stats(self) -> list[dict[str, Any]]:
        """Return the stored recipes with how they went so far."""
        history = sorted(
            [*self.days.values(), *self.cook_log], key=lambda day: day["date"]
        )
        recipes = []
        for recipe in self.recipes.values():
            own = [day for day in history if day.get("recipe_id") == recipe["id"]]
            cooked = [day for day in own if day["status"] == STATUS_COOKED]
            ratings = [day["rating"] for day in cooked if day["rating"]]
            recipes.append(
                {
                    "id": recipe["id"],
                    "name": recipe["name"],
                    "minutes": recipe["minutes"],
                    "tags": recipe["tags"],
                    "times_cooked": len(cooked),
                    "last_cooked": cooked[-1]["date"] if cooked else None,
                    "last_rating": ratings[-1] if ratings else None,
                    "average_rating": round(sum(ratings) / len(ratings), 1)
                    if ratings
                    else None,
                    "history": [
                        {
                            "date": day["date"],
                            "rating": day["rating"],
                            "comment": day["comment"],
                            "servings": day["servings"],
                        }
                        for day in reversed(cooked)
                        if day["rating"] or day["comment"]
                    ],
                }
            )
        return recipes

    def planning_context(self) -> dict[str, Any]:
        """Return everything a planner needs to know."""
        today = self.today()
        recent = self.days_between(today - timedelta(days=RECENT_MEAL_DAYS), today)
        since = (today - timedelta(days=RECENT_MEAL_DAYS)).isoformat()
        return {
            "today": today.isoformat(),
            "weekday": today.strftime("%A"),
            "plan_weekdays": self.settings.plan_weekdays,
            "fresh_shopping_weekday": self.settings.fresh_weekday,
            "next_plan_day": self.next_plan_day().isoformat(),
            "preferences": self.preferences,
            "appliances": self.appliances,
            "stores": self.stores_view(),
            "upcoming_plan": [
                self._compact_day(day)
                for day in self.days_between(
                    today, today + timedelta(days=PLAN_HORIZON_DAYS)
                )
            ],
            "recent_meals": [
                self._compact_day(day)
                for day in recent
                if day["status"] != STATUS_PLANNED or day["date"] < today.isoformat()
            ]
            + [
                self._compact_day(meal)
                for meal in self.cook_log
                if meal["date"] >= since
            ],
            "adhoc_meals": [
                {
                    "id": meal["id"],
                    "recipe_id": meal["recipe_id"],
                    "servings": meal["servings"],
                }
                for meal in self.adhoc
            ],
            "recipes": self._recipe_stats(),
            "inventory": self.sorted_inventory(),
            "expiring_soon": self.expiring(),
            "audit": self.audit_view(),
            "open_shopping": [
                self.shopping_view(item) for item in self.shopping if not item["done"]
            ],
        }

    @staticmethod
    def _compact_day(day: dict[str, Any]) -> dict[str, Any]:
        """Return a day without its full recipe."""
        return {
            "date": day["date"],
            "title": day["title"],
            "recipe_id": day.get("recipe_id"),
            "servings": day["servings"],
            "status": day["status"],
            "rating": day["rating"],
            "comment": day["comment"],
            "note": day["note"],
        }

    @staticmethod
    def shopping_view(item: dict[str, Any]) -> dict[str, Any]:
        """Return a shopping item for callers."""
        return {
            "id": item["id"],
            "name": item["name"],
            "amount": item["amount_text"],
            "need": item["need_text"],
            "left_over": item["leftover_text"],
            "price": item["price"],
            "store": item["store"],
            "section": item["section"],
            "buy_on": item["buy_on"],
            "later": item["later"],
            "offer": item["offer"],
            "for": item["for"],
            "source": item["source"],
            "done": item["done"],
        }

    async def async_save(self) -> None:
        """Write pending changes now, a reload would otherwise lose them."""
        await self._store.async_save(self._data_to_save())

    @callback
    def _async_changed(self) -> None:
        """Schedule a save and notify listeners."""
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        async_dispatcher_send(self.hass, SIGNAL_UPDATED)

    def _data_to_save(self) -> dict[str, Any]:
        """Return the data to store, the shopping rows are derived."""
        return {
            "recipes": self.recipes,
            "days": self.days,
            "manual": self.manual,
            "bought": self.bought,
            "hidden": self.hidden,
            "inventory": self.inventory,
            "audit": self.audit,
            "preferences": self.preferences,
            "store_sections": self.store_sections,
            "adhoc": self.adhoc,
            "cook_log": self.cook_log,
            "cooking": self.cooking,
            "appliances": self.appliances,
            "purchases": self.purchases,
            "consumed_until": self.consumed_until,
        }
