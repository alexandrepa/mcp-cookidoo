# Changelog

## [1.4.0] - 2027-01-01

### Added
- `copy_recipe_to_custom`: copy a catalogue recipe into the user's custom recipes to adapt it,
  optionally scaled to other servings
- `delete_custom_recipe`: permanently delete a custom recipe. Without `confirm=true` it only
  names the recipe it would delete

### Changed
- `upload_custom_recipe` and `update_custom_recipe` return the steps as Cookidoo shows them, with
  the settings written out

### Fixed
- Recipes whose steps link part of an ingredient ("20 g of butter" out of 70 g), as copies of
  catalogue recipes do, could not be updated: those links are now marked with `partial`
- Time ranges ("12-13 min") in the settings of a step lost their end when a recipe was updated.
  They are kept as `time_max`, and `get_custom_recipe` warns about the other ranges it cannot keep

The new tools come from ideas in @herp75's fork (#12)

## [1.3.0] - 2027-01-01

### Added
- Settings written into the steps are in Portuguese when the account's language is Portuguese
  (#14, by @joaorua)
- `LICENSE` file (MIT, as already declared)

### Fixed
- Several tool calls sent at once before the first login could fail with "Session is closed":
  they now share one login (#12, reported by @herp75)
- `generate_recipe_structure` accepted steps that the upload then refused, when the text already
  contained the written setting, e.g. "Rice cooker {settings}" (#12, reported by @herp75)
- A refused login shows a readable error instead of a long URL, which could contain the
  account's email
- Steps starting with a quantity lost part of it: "1.5 l of water" became "5 l of water" and
  "2-3 minutes" became "3 minutes"
- Some recipes read with `get_custom_recipe` could not be saved again: more than 20 servings,
  more than 24 hours, or an active time longer than the total. The limits are now 200 servings
  and 30 days
- `get_custom_recipe` warns when a step has machine settings this server does not support, which
  `update_custom_recipe` would remove
- When Cookidoo refuses to renew the session, the server logs in again instead of failing every
  call until `connect_to_cookidoo`
- HTML entities such as `&amp;` are decoded in the steps and notes of catalogue recipes
- The `create_thermomix_recipe` prompt failed on dish names containing a backslash

Most of these were first found and fixed by @herp75 in their fork (#12)

## [1.2.0] - 2027-01-01

### Changed
- The tool descriptions now state the structured step format and recommend it for every step
  that uses the Thermomix, since some MCP clients only show the first part of a tool
  description and not the server instructions or prompts. Plain-text steps are still accepted

### Fixed
- Creating and updating custom recipes failed with a 400: Cookidoo only accepts one section of
  a recipe per request (#16), and rejects changes for about two seconds after a creation (#17)

## [1.1.0] - 2026-10-20

### Added
- Guided cooking: a recipe step can be an object whose Thermomix settings are written into its
  text and preset on the machine: manual settings (time, temperature, speed, reverse) and the
  dough, browning, steaming, turbo, rice cooker, warm-up and blend modes, with the limits the
  Cookidoo API accepts. Plain-text steps are unchanged
- Ingredient links: words of a step can be linked to a line of the ingredient list
- `get_custom_recipe` returns steps with settings and links in the same format (read from the
  raw API response, so turbo pulses and sub-second times are kept), so editing a recipe keeps
  them
- The `create_thermomix_recipe` prompt asks for structured steps

## [1.0.0] - 2026-10-20

First stable release, rebuilt on cookidoo-api 0.19 and FastMCP 4.

### Added
- `search_recipes`: search the catalogue by keywords and/or ingredients, with a maximum total time
- `list_custom_recipes`, `get_custom_recipe` and `update_custom_recipe` to read and edit your own recipes
- `create_thermomix_recipe` MCP prompt (English / French) for the guided recipe workflow
- Automatic login on first use; `connect_to_cookidoo` is now optional
- `COOKIDOO_COUNTRY`, `COOKIDOO_LANGUAGE` and `COOKIDOO_DEVICE` settings
- STDIO entrypoint (`uv run server.py`) for Claude Desktop / Claude Code
- Docker image published to `ghcr.io/alexandrepa/mcp-cookidoo`
- Tests and CI

### Changed
- Recipe creation uses cookidoo-api's native custom-recipe API instead of hand-written HTTP calls
- `generate_recipe_structure` accepts lists, and only splits text on new lines, so ingredients like "300 g potatoes, sliced" stay intact
- Tool errors are reported as MCP errors, and tools carry read-only / write annotations
- Requires Python 3.12+; dependencies managed with uv (`pyproject.toml`, `uv.lock`)

### Fixed
- Recipe upload failing with recent cookidoo-api versions (`'Cookidoo' object has no attribute 'auth_data'`)
- TLS certificate verification was disabled
- Debug output on stdout broke the STDIO transport
- Blocking `time.sleep` in async code
- Recipe URLs starting with `https://https://`
- `get_recipe_details` never showed the steps and showed seconds as minutes

## [0.1.0] - 2025-10-12

Initial version: connect, get recipe details, generate and upload custom recipes.

[1.0.0]: https://github.com/alexandrepa/mcp-cookidoo/releases/tag/v1.0.0
