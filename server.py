"""
Cookidoo MCP Server

Main server file containing MCP tool definitions for interacting with Cookidoo.
"""

import html
import json
import re
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field, ValidationError

from cookidoo_service import CookidooService, load_cookidoo_settings
from guided import from_raw, loses_settings, to_instruction
from schemas import MAX_SERVINGS, CustomRecipe, Step

PROMPTS_DIR = Path(__file__).parent
VERSION = tomllib.loads((PROMPTS_DIR / "pyproject.toml").read_text())["project"]["version"]
READ_ONLY = {"readOnlyHint": True, "openWorldHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
DESTRUCTIVE = {**WRITE, "destructiveHint": True}

# "1. ", "2) ", "3- ", "- " or "1.Mix", but not a quantity: "1.5 l of water", "2-3 minutes"
_NUMBERING = re.compile(r"^\s*(?:(?:\d+[.)-]|[-•*])\s+|(?:\d+[.)]|[-•*])(?=[^\W\d]))")

# Module-level authenticated session, created lazily on first use
_cookidoo_service: CookidooService | None = None


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncIterator[None]:
    try:
        yield
    finally:
        if _cookidoo_service is not None:
            await _cookidoo_service.close()


mcp = FastMCP(
    "cookidoo-mcp-server",
    version=VERSION,
    instructions=(
        "Tools for the Thermomix Cookidoo platform: search recipes, read them, and create, "
        "copy, edit or delete the user's own custom recipes. Write recipes with "
        "generate_recipe_structure: steps that use the Thermomix are structured, so their "
        "settings are preset on the machine. Always show a recipe to the user and get explicit "
        "approval before creating, updating or deleting it."
    ),
    lifespan=lifespan,
)


def _get_service() -> CookidooService:
    global _cookidoo_service
    if _cookidoo_service is None:
        try:
            _cookidoo_service = CookidooService(load_cookidoo_settings())
        except ValueError as e:
            raise ToolError(f"Configuration error: {e}") from e
    return _cookidoo_service


def _steps(value: list[str | Step] | str) -> list[str | Step]:
    """Accept a list of plain or structured steps, or a string with one step per line."""
    if isinstance(value, str):
        return _lines(value, strip_numbering=True)
    steps: list[str | Step] = []
    for step in value:
        steps += [step] if isinstance(step, Step) else _lines([step], strip_numbering=True)
    return steps


def _lines(value: list[str] | str, strip_numbering: bool = False) -> list[str]:
    """Accept a list, or a string with one item per line (commas are kept)."""
    items = value.split("\n") if isinstance(value, str) else value
    if strip_numbering:
        items = [_NUMBERING.sub("", item) for item in items]
    return [item.strip() for item in items if item.strip()]


def _split_list(text: str) -> list[str]:
    """Split on newlines if present, otherwise on commas."""
    parts = text.split("\n") if "\n" in text else text.split(",")
    return [part.strip() for part in parts if part.strip()]


def _describe(error: Exception) -> str:
    """The error message, with the HTTP status cookidoo-api leaves in the cause."""
    cause = error.__cause__
    status = getattr(cause, "status", None)
    if status is None:
        return str(error)
    reason = "rate limited, try again in a minute" if status == 429 else cause.message
    return f"{error} (HTTP {status}: {reason})"


def _parse_recipe_json(recipe_json: str) -> CustomRecipe:
    try:
        return CustomRecipe.model_validate_json(recipe_json)
    except ValidationError as e:
        raise ToolError(f"Invalid recipe data: {e}") from e


def _check_rendering(recipe: CustomRecipe) -> None:
    """Refuse the steps the upload would refuse once their settings are written out."""
    try:
        language = _get_service().settings.language
    except ToolError:
        return  # not configured: recipes can still be validated, but not uploaded
    for number, step in enumerate(recipe.steps, 1):
        try:
            to_instruction(step, language)
        except ValueError as e:
            raise ToolError(f"Validation failed: step {number}: {e}") from e


def _check_id(recipe_id: str) -> str:
    """Refuse anything but an ID, as it becomes part of the URL of the request."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", recipe_id):
        raise ToolError(f"Invalid recipe ID: {recipe_id!r}")
    return recipe_id


def _written_steps(recipe: CustomRecipe) -> str:
    """The steps as Cookidoo shows them, with the settings written into the text."""
    language = _get_service().settings.language
    lines = ["Steps as shown on Cookidoo:"]
    for number, step in enumerate(recipe.steps, 1):
        instruction = to_instruction(step, language)
        text = instruction if isinstance(instruction, str) else instruction.text
        lines.append(f"{number}. {text}")
    return "\n".join(lines)


def _minutes(seconds: int | None) -> str:
    return f"{round(seconds / 60)} min" if seconds else "?"


def _strip_markup(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ").strip()


@mcp.tool(annotations=READ_ONLY)
async def connect_to_cookidoo() -> str:
    """
    Authenticate with Cookidoo using the credentials from the environment / .env file.

    Optional: every other tool connects automatically on first use. Call this to
    check the configuration or to force a fresh login.
    """
    service = _get_service()
    try:
        await service.login()
    except Exception as e:
        raise ToolError(f"Connection failed: {_describe(e)}") from e
    return f"Connected to {service.localization_url} as {service.settings.email}"


@mcp.tool(annotations=READ_ONLY)
async def search_recipes(
    query: str = "",
    ingredients: str = "",
    max_total_time: int | None = None,
    max_results: int = 10,
) -> str:
    """
    Search the Cookidoo recipe catalogue.

    Use this to find inspiration or recipes based on what is in the fridge, then pass
    the returned IDs to get_recipe_details.

    Args:
        query: Free-text query (e.g. "risotto", "quick soup")
        ingredients: Ingredients that must be used, comma- or newline-separated
        max_total_time: Maximum total time in minutes
        max_results: Maximum number of recipes to return (default: 10)
    """
    if not (query or ingredients):
        raise ToolError("Provide a query and/or a list of ingredients.")
    try:
        result = await _get_service().search_recipes(
            query=query,
            ingredients=_split_list(ingredients),
            max_total_time=max_total_time,
            max_results=max_results,
        )
    except Exception as e:
        raise ToolError(f"Search failed: {_describe(e)}") from e

    if not result.recipes:
        return "No recipes found. Try fewer or more common ingredients."
    lines = [f"Found {len(result.recipes)} recipes:", ""]
    for i, hit in enumerate(result.recipes, 1):
        lines.append(f"{i}. {hit.name}\n   ID: {hit.id} | {hit.url}")
    return "\n".join(lines)


@mcp.tool(annotations=READ_ONLY)
async def get_recipe_details(recipe_id: str) -> str:
    """
    Get the full details of a Cookidoo catalogue recipe: ingredients, steps, times.

    Args:
        recipe_id: The Cookidoo recipe ID (e.g. "r59322", "r907015")
    """
    try:
        recipe = await _get_service().get_recipe_details(recipe_id)
    except Exception as e:
        raise ToolError(f"Failed to get recipe details: {_describe(e)}") from e

    lines = [
        f"Name: {recipe.name}",
        f"ID: {recipe.id}",
        f"Servings: {recipe.serving_size}",
        f"Active time: {_minutes(recipe.active_time)}",
        f"Total time: {_minutes(recipe.total_time)}",
        f"Difficulty: {recipe.difficulty}",
    ]
    if recipe.utensils:
        lines.append(f"Utensils: {', '.join(recipe.utensils)}")

    lines += ["", "Ingredients:"]
    for ingredient in recipe.ingredients:
        line = "  - " + " ".join(p for p in (ingredient.description, ingredient.name) if p)
        if ingredient.preparation:
            line += f", {ingredient.preparation}"
        lines.append(line)

    step_number = 0
    for group in recipe.step_groups:
        lines += ["", f"{group.title}:" if group.title else "Steps:"]
        for step in group.recipe_steps:
            step_number += 1
            lines.append(f"{step_number}. {_strip_markup(step.formatted_text)}")

    if recipe.notes:
        lines += ["", "Notes:", *(f"  - {_strip_markup(note)}" for note in recipe.notes)]
    lines += ["", f"URL: {recipe.url}"]
    return "\n".join(lines)


@mcp.tool(annotations=READ_ONLY)
async def list_custom_recipes() -> str:
    """List the custom recipes created on the user's Cookidoo account."""
    try:
        recipes = await _get_service().list_custom_recipes()
    except Exception as e:
        raise ToolError(f"Failed to list custom recipes: {_describe(e)}") from e

    if not recipes:
        return "No custom recipes on this account yet."
    return "\n".join(
        f"- {r.name} ({r.serving_size} servings, {_minutes(r.total_time)})\n  ID: {r.id} | {r.url}"
        for r in recipes
    )


@mcp.tool(annotations=READ_ONLY)
async def get_custom_recipe(recipe_id: str) -> str:
    """
    Get one of the user's custom recipes as JSON, in the format expected by
    update_custom_recipe. Use it as the starting point before editing. Steps with
    machine settings or ingredient links come back as structured steps.

    Args:
        recipe_id: The custom recipe ID returned by list_custom_recipes
    """
    try:
        r, instructions = await _get_service().get_custom_recipe(recipe_id)
    except Exception as e:
        raise ToolError(f"Failed to get custom recipe: {_describe(e)}") from e

    steps = [from_raw(instruction, r.ingredients) for instruction in instructions]
    lossy = [
        str(number)
        for number, (instruction, step) in enumerate(zip(instructions, steps, strict=True), 1)
        if loses_settings(instruction, step)
    ]
    warning = ""
    if lossy:
        warning = (
            f"Warning: step(s) {', '.join(lossy)} have machine settings, or ranges of values "
            "written with them, that this server cannot represent. They are missing below, and "
            "update_custom_recipe would remove them. Tell the user before updating.\n\n"
        )
    total_time = max(1, round(r.total_time / 60))
    recipe = {
        "name": r.name,
        "ingredients": r.ingredients,
        "steps": [s if isinstance(s, str) else s.model_dump() for s in steps],
        "servings": r.serving_size,
        # Cookidoo may hold an active time longer than the total, which CustomRecipe refuses
        "prep_time": min(max(1, round(r.active_time / 60)), total_time),
        "total_time": total_time,
        "hints": r.hints or None,
    }
    return f"{warning}URL: {r.url}\n\n{json.dumps(recipe, indent=2, ensure_ascii=False)}"


@mcp.tool(annotations=READ_ONLY)
async def generate_recipe_structure(
    name: str,
    ingredients: list[str] | str,
    steps: list[str | Step] | str,
    servings: int = 4,
    prep_time: int = 30,
    total_time: int = 60,
    hints: list[str] | str = "",
) -> str:
    """
    Generate and validate a recipe structure ready for upload to Cookidoo.

    Every step where the Thermomix runs should be a structured step, so that its settings are
    preset on the machine in guided cooking. Settings written as plain text ("5 sec/speed 5")
    are accepted but not preset: keep plain text for steps without the machine (preheat the
    oven, serve…).

    Structured step: {"text": "… {settings} …", "settings": [...], "ingredients": [...]}
    - The text holds one {settings} placeholder per setting. The server writes the setting
      there in the account's language: never write times, temperatures or speeds yourself.
    - A setting is manual by default: {"time": seconds, "temperature": "37"…"120" or "varoma"
      (optional), "speed": "soft" (stirring) or "0.5"…"10", "reverse": true/false}.
    - Or a mode: {"mode": "dough", "time"}; {"mode": "browning", "time" (max 1800),
      "temperature": "140"…"160", "power": "gentle"/"intense"}; {"mode": "steaming", "time",
      "speed" (max "5"), "reverse", "accessory": "varoma"/"simmering_basket"/
      "varoma_and_simmering_basket"}; {"mode": "turbo", "time": 0.5/1/2, "pulses": 1…10};
      {"mode": "rice_cooker"}; {"mode": "warm_up", "temperature", "speed"};
      {"mode": "blend", "time", "speed"}. The server writes the mode's name, so write
      "then start {settings}" rather than "knead {settings}".
    - "ingredients" links words of the text to a line of the ingredient list, e.g.
      [{"text": "the onion", "ingredient": "1 onion, halved"}]. Link the ingredients each
      step adds.

    Example: {"text": "Add the onion and the oil, then sauté {settings}.", "settings":
    [{"time": 180, "temperature": "120", "speed": "1", "reverse": true}], "ingredients":
    [{"text": "the onion", "ingredient": "1 onion, halved"}]}

    Returns the validated JSON: show the recipe to the user, then pass it unchanged to
    upload_custom_recipe or update_custom_recipe.

    Args:
        name: Recipe name (required)
        ingredients: Ingredients with quantities, as a list (or one per line)
        steps: Steps as a list: structured steps (see above) or plain text
        servings: Number of servings (default: 4, range: 1-200)
        prep_time: Active preparation time in minutes (default: 30)
        total_time: Total time in minutes, at least prep_time (default: 60)
        hints: Optional cooking tips, as a list (or one per line)
    """
    try:
        recipe = CustomRecipe(
            name=name,
            ingredients=_lines(ingredients),
            steps=_steps(steps),
            servings=servings,
            prep_time=prep_time,
            total_time=total_time,
            hints=_lines(hints) or None,
        )
    except ValidationError as e:
        raise ToolError(f"Validation failed: {e}") from e
    _check_rendering(recipe)
    return recipe.model_dump_json(indent=2)


@mcp.tool(annotations=WRITE)
async def upload_custom_recipe(recipe_json: str) -> str:
    """
    Create a brand new custom recipe on the user's Cookidoo account.

    Build the recipe with generate_recipe_structure first: steps that use the Thermomix should
    be structured steps, so their settings are preset on the machine. Only call this after
    the user explicitly approved the recipe.

    Args:
        recipe_json: The validated recipe JSON from generate_recipe_structure
    """
    recipe = _parse_recipe_json(recipe_json)
    try:
        created = await _get_service().create_custom_recipe(recipe)
    except Exception as e:
        raise ToolError(f"Upload failed: {_describe(e)}") from e
    return (
        f"Recipe '{created.name}' created.\nRecipe ID: {created.id}\nURL: {created.url}\n\n"
        f"{_written_steps(recipe)}"
    )


@mcp.tool(annotations={**DESTRUCTIVE, "idempotentHint": True})
async def update_custom_recipe(recipe_id: str, recipe_json: str) -> str:
    """
    Replace the content of an existing custom recipe on Cookidoo.

    Get the current version with get_custom_recipe, edit it (steps that use the Thermomix
    stay structured steps, see generate_recipe_structure), show the result to the user and
    only call this after their explicit approval.

    Args:
        recipe_id: The custom recipe ID returned by list_custom_recipes
        recipe_json: The full, validated recipe JSON (same format as upload_custom_recipe)
    """
    recipe = _parse_recipe_json(recipe_json)
    try:
        updated = await _get_service().update_custom_recipe(recipe_id, recipe)
    except Exception as e:
        raise ToolError(f"Update failed: {_describe(e)}") from e
    return (
        f"Recipe '{updated.name}' updated.\nRecipe ID: {updated.id}\nURL: {updated.url}\n\n"
        f"{_written_steps(recipe)}"
    )


@mcp.tool(annotations=WRITE)
async def copy_recipe_to_custom(
    recipe_id: str, servings: Annotated[int, Field(ge=1, le=MAX_SERVINGS)] | None = None
) -> str:
    """
    Copy a Cookidoo catalogue recipe into a new custom recipe on the user's account.

    Use it to adapt a catalogue recipe: read the copy with get_custom_recipe, edit it and save
    it with update_custom_recipe. The catalogue recipe is not changed, and each call creates
    another copy. Only call this when the user asked for a copy or agreed to it.

    Args:
        recipe_id: The catalogue recipe ID returned by search_recipes (e.g. "r59322")
        servings: Servings of the copy, to scale the recipe (default: as the original).
            Cookidoo only offers some sizes for each recipe
    """
    _check_id(recipe_id)
    try:
        copy = await _get_service().copy_recipe_to_custom(recipe_id, servings)
    except Exception as e:
        hint = ""
        if servings is not None and getattr(e.__cause__, "status", None) == 404:
            hint = f". Cookidoo may not offer this recipe for {servings} servings: try without"
        raise ToolError(f"Copy failed: {_describe(e)}{hint}") from e
    return (
        f"Recipe copied as '{copy.name}' ({copy.serving_size} servings).\n"
        f"Custom recipe ID: {copy.id}\nURL: {copy.url}"
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_custom_recipe(recipe_id: str, confirm: bool = False) -> str:
    """
    Permanently delete one of the user's custom recipes. This cannot be undone.

    Without confirm=true, nothing is deleted and the name of the recipe is returned: show it
    to the user, and only pass confirm=true after their explicit approval.

    Args:
        recipe_id: The custom recipe ID returned by list_custom_recipes
        confirm: True once the user approved the deletion of this recipe
    """
    _check_id(recipe_id)
    service = _get_service()
    try:
        recipe, _ = await service.get_custom_recipe(recipe_id)
        if confirm:
            await service.delete_custom_recipe(recipe_id)
    except Exception as e:
        raise ToolError(f"Delete failed: {_describe(e)}") from e
    if not confirm:
        return (
            f"Nothing deleted yet. This would permanently delete '{recipe.name}' "
            f"({recipe_id}). Ask the user to confirm, then call again with confirm=true."
        )
    return f"Recipe '{recipe.name}' ({recipe_id}) deleted."


@mcp.prompt
def create_thermomix_recipe(dish: str, language: str = "en") -> str:
    """
    Guided workflow to write a Thermomix recipe for a dish and upload it to Cookidoo.

    Args:
        dish: The dish to create, e.g. "Creamy mushroom and parmesan risotto"
        language: "en" or "fr"
    """
    filename = "prompt_FR.md" if language.lower().startswith("fr") else "prompt.md"
    template = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
    return re.sub(r"\[[^\]]*\]", lambda _: f'"{dish}"', template, count=1)


if __name__ == "__main__":
    mcp.run()
