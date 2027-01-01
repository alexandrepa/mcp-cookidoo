import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientResponseError
from cookidoo_api import (
    Cookidoo,
    CookidooAuthException,
    CookidooLocalizationConfig,
    CookidooRequestException,
)
from fastmcp import Client
from fastmcp.exceptions import ToolError
from yarl import URL

import server
from cookidoo_service import (
    PATCH_SECTIONS,
    CookidooService,
    CookidooSettings,
    SectionedCookidoo,
    load_cookidoo_settings,
)
from guided import to_instruction
from schemas import CustomRecipe, Step

RECIPE = {
    "name": "Cookies",
    "ingredients": ["200 g flour", "100 g butter"],
    "steps": ["Mix 20 sec/speed 4", "Bake 12 min at 180°C"],
    "servings": 6,
    "prep_time": 15,
    "total_time": 30,
    "hints": None,
}


@pytest.fixture
def service(monkeypatch):
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x"))
    for name in (
        "login",
        "search_recipes",
        "get_recipe_details",
        "list_custom_recipes",
        "get_custom_recipe",
        "create_custom_recipe",
        "update_custom_recipe",
        "copy_recipe_to_custom",
        "delete_custom_recipe",
    ):
        monkeypatch.setattr(svc, name, AsyncMock())
    monkeypatch.setattr(server, "_cookidoo_service", svc)
    return svc


async def call(tool, **args):
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, args)
        return result.content[0].text


async def test_all_tools_registered():
    async with Client(server.mcp) as client:
        names = {t.name for t in await client.list_tools()}
        prompts = {p.name for p in await client.list_prompts()}
    assert names == {
        "connect_to_cookidoo",
        "search_recipes",
        "get_recipe_details",
        "list_custom_recipes",
        "get_custom_recipe",
        "generate_recipe_structure",
        "upload_custom_recipe",
        "update_custom_recipe",
        "copy_recipe_to_custom",
        "delete_custom_recipe",
    }
    assert prompts == {"create_thermomix_recipe"}


async def test_server_reports_project_version():
    async with Client(server.mcp) as client:
        assert client.server_info.version == server.VERSION == "1.4.0"


async def test_generate_recipe_structure_round_trips_to_upload(service):
    service.create_custom_recipe.return_value = SimpleNamespace(
        name="Cookies", id="01ABC", url="https://cookidoo.fr/created-recipes/fr-FR/01ABC"
    )
    generated = await call(
        "generate_recipe_structure",
        name="Cookies",
        ingredients="200 g flour\n100 g butter",
        steps="1. Mix 20 sec/speed 4\n2) Bake 12 min at 180°C",
        servings=6,
        prep_time=15,
        total_time=30,
    )
    assert json.loads(generated) == RECIPE

    text = await call("upload_custom_recipe", recipe_json=generated)
    assert "01ABC" in text
    service.create_custom_recipe.assert_awaited_once_with(CustomRecipe(**RECIPE))


async def test_generate_keeps_commas_and_accepts_lists(service):
    generated = await call(
        "generate_recipe_structure",
        name="Quiche",
        ingredients=["300 g potatoes, sliced", "2 eggs"],
        steps="1. Slice 5 sec/speed 5\n- Bake 30 min, 180°C",
        hints="Serve warm, with salad",
    )
    recipe = json.loads(generated)
    assert recipe["ingredients"] == ["300 g potatoes, sliced", "2 eggs"]
    assert recipe["steps"] == ["Slice 5 sec/speed 5", "Bake 30 min, 180°C"]
    assert recipe["hints"] == ["Serve warm, with salad"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1. Mix", "Mix"),
        ("2) Mix", "Mix"),
        ("3- Mix", "Mix"),
        ("- Mix", "Mix"),
        ("4.Éplucher", "Éplucher"),
        ("•Mix", "Mix"),
        ("1. 1.5 l of water", "1.5 l of water"),
        ("1.5 l of water", "1.5 l of water"),
        ("2-3 minutes of rest", "2-3 minutes of rest"),
        ("-18°C: freeze", "-18°C: freeze"),
    ],
)
def test_numbering_is_removed_but_not_quantities(text, expected):
    assert server._steps(text) == server._steps([text]) == [expected]


async def test_prep_time_cannot_exceed_total_time(service):
    with pytest.raises(ToolError, match="prep_time"):
        await call(
            "generate_recipe_structure",
            name="x",
            ingredients="a",
            steps="b",
            prep_time=40,
            total_time=30,
        )


async def test_upload_rejects_invalid_json(service):
    with pytest.raises(ToolError, match="Invalid recipe data"):
        await call("upload_custom_recipe", recipe_json="{not json")
    service.create_custom_recipe.assert_not_awaited()


def http_error(status, message):
    error = CookidooRequestException("Update custom recipe failed due to request exception.")
    error.__cause__ = ClientResponseError(None, (), status=status, message=message)
    return error


@pytest.mark.parametrize(
    "status, message, expected",
    [
        (400, "Bad Request", "(HTTP 400: Bad Request)"),
        (429, "Too Many Requests", "(HTTP 429: rate limited, try again in a minute)"),
    ],
)
async def test_errors_report_http_status(service, status, message, expected):
    service.update_custom_recipe.side_effect = http_error(status, message)
    with pytest.raises(ToolError) as raised:
        await call("update_custom_recipe", recipe_id="01ABC", recipe_json=json.dumps(RECIPE))
    assert str(raised.value).endswith(expected)


async def test_recipe_patch_is_split_into_editor_sections():
    payload = Cookidoo._build_custom_recipe_payload(
        name="Soupe",
        ingredients=["1 oignon"],
        steps=["Éplucher."],
        servings=4,
        active_time=600,
        total_time=1800,
        hints=["Chaud"],
        machine_types=["TM6"],
        unit_text="portion",
        image=None,
        image_owned_by_user=False,
        work_status="PRIVATE",
        requires_annotations_check=False,
    )
    client = SectionedCookidoo.__new__(SectionedCookidoo)
    with patch.object(Cookidoo, "_patch_custom_recipe", AsyncMock()) as single_patch:
        await client._patch_custom_recipe("01ABC", {**payload, "newField": 1}, "update")
    parts = [c.args[1] for c in single_patch.await_args_list]
    assert [tuple(part) for part in parts[:-1]] == list(PATCH_SECTIONS)
    assert parts[-1] == {"newField": 1}
    assert {k: v for part in parts for k, v in part.items()} == {**payload, "newField": 1}


@pytest.mark.parametrize(
    "outcomes, succeeds, calls",
    [
        ([400, 400, None, None], True, 4),  # recipe just created: the first section is retried
        ([400] * 5, False, 5),  # gives up after the last delay
        ([429], False, 1),  # other errors are not retried
        ([None, 400], False, 2),  # nor are later sections
    ],
)
async def test_first_patch_is_retried_on_new_recipe(outcomes, succeeds, calls):
    client = SectionedCookidoo.__new__(SectionedCookidoo)
    effects = [status and http_error(status, "x") for status in outcomes]
    with (
        patch.object(Cookidoo, "_patch_custom_recipe", AsyncMock(side_effect=effects)) as patched,
        patch("cookidoo_service.asyncio.sleep", AsyncMock()),
    ):
        update = client._patch_custom_recipe("01ABC", {"name": "a", "hints": "b"}, "update")
        if succeeds:
            await update
        else:
            with pytest.raises(CookidooRequestException):
                await update
    assert patched.await_count == calls


async def test_search_splits_ingredients(service):
    service.search_recipes.return_value = SimpleNamespace(
        total=1, recipes=[SimpleNamespace(name="Gratin", id="r1", url="https://x/r1")]
    )
    text = await call("search_recipes", ingredients="chicken, zucchini")
    assert "Gratin" in text and "r1" in text
    assert service.search_recipes.await_args.kwargs["ingredients"] == ["chicken", "zucchini"]


async def test_search_requires_criteria(service):
    with pytest.raises(ToolError):
        await call("search_recipes")


async def test_get_recipe_details_formats_steps_and_times(service):
    service.get_recipe_details.return_value = SimpleNamespace(
        id="r1",
        name="Soup",
        serving_size=4,
        active_time=600,
        total_time=1800,
        difficulty="easy",
        utensils=[],
        ingredients=[SimpleNamespace(name="carrots", description="300 g", preparation="sliced")],
        step_groups=[
            SimpleNamespace(
                title="", recipe_steps=[SimpleNamespace(formatted_text="Cook <b>20 min</b>")]
            )
        ],
        notes=[],
        url="https://x/r1",
    )
    text = await call("get_recipe_details", recipe_id="r1")
    assert "Total time: 30 min" in text
    assert "  - 300 g carrots, sliced" in text
    assert "1. Cook 20 min" in text


def custom_recipe(steps, ingredients):
    """What CookidooService.get_custom_recipe returns: the recipe and its raw steps."""
    recipe = SimpleNamespace(
        name="Soupe",
        ingredients=ingredients,
        serving_size=6,
        active_time=900,
        total_time=1800,
        hints=[],
        url="https://x",
    )
    instructions = [to_instruction(step, "fr-FR") for step in steps]
    return recipe, Cookidoo._process_recipe_steps(instructions, ingredients)


async def test_get_custom_recipe_returns_editable_json(service):
    recipe, raw = custom_recipe(RECIPE["steps"], RECIPE["ingredients"])
    recipe.name = "Cookies"
    service.get_custom_recipe.return_value = (recipe, raw)
    text = await call("get_custom_recipe", recipe_id="01ABC")
    assert json.loads(text.split("\n\n", 1)[1]) == RECIPE


@pytest.mark.parametrize(
    "stored, expected",
    [
        ({"serving_size": 24}, {"servings": 24}),
        ({"total_time": 48 * 3600}, {"total_time": 2880}),
        ({"active_time": 3600, "total_time": 1800}, {"prep_time": 30, "total_time": 30}),
        ({"active_time": 0, "total_time": 0}, {"prep_time": 1, "total_time": 1}),
    ],
)
async def test_recipes_read_can_be_saved_again(service, stored, expected):
    recipe, raw = custom_recipe(["Servir."], ["1 oignon"])
    vars(recipe).update(stored)
    service.get_custom_recipe.return_value = (recipe, raw)
    text = await call("get_custom_recipe", recipe_id="01ABC")
    data = CustomRecipe.model_validate_json(text.split("\n\n", 1)[1]).model_dump()
    assert {key: data[key] for key in expected} == expected


async def test_partial_ingredient_links_round_trip(service):
    link = {"text": "20 g de beurre", "ingredient": "20 g de beurre", "partial": True}
    step = {**SAUTE, "text": "Mettre 20 g de beurre et l'oignon {settings}."}
    step["ingredients"] = [link, *SAUTE["ingredients"]]
    ingredients = ["70 g de beurre", "1 oignon"]
    service.get_custom_recipe.return_value = custom_recipe([Step(**step)], ingredients)

    text = await call("get_custom_recipe", recipe_id="01ABC")
    assert text.startswith("URL: ")
    recipe_json = text.split("\n\n", 1)[1]
    assert json.loads(recipe_json)["steps"] == [step]  # only the partial link is marked

    saved = SimpleNamespace(name="Soupe", id="01ABC", url="https://x")
    service.update_custom_recipe.return_value = saved
    await call("update_custom_recipe", recipe_id="01ABC", recipe_json=recipe_json)
    sent = service.update_custom_recipe.await_args.args[1]
    raw = Cookidoo._process_recipe_steps([to_instruction(sent.steps[0], "fr-FR")], ingredients)
    assert raw[0]["annotations"][1] == {
        "type": "INGREDIENT",
        "data": {"description": "20 g de beurre"},
        "position": {"offset": 7, "length": 14},
    }

    del link["partial"]
    with pytest.raises(ToolError, match="not in the ingredient list"):
        await call("generate_recipe_structure", name="Soupe", ingredients=ingredients, steps=[step])


async def test_get_custom_recipe_warns_about_unsupported_settings(service):
    recipe, raw = custom_recipe(["Éplucher.", Step(**SAUTE)], ["1 oignon"])
    raw.append(
        {
            "type": "STEP",
            "text": "Cuire sous vide 1 h.",
            "annotations": [
                {
                    "type": "MODE",
                    "name": "sous_vide",
                    "data": {"time": 3600},
                    "position": {"offset": 6, "length": 13},
                }
            ],
        }
    )
    service.get_custom_recipe.return_value = (recipe, raw)
    assert (await call("get_custom_recipe", recipe_id="01ABC")).startswith("Warning: step(s) 3 ")
    service.get_custom_recipe.return_value = (recipe, raw[:2])
    assert (await call("get_custom_recipe", recipe_id="01ABC")).startswith("URL: ")


def test_strip_markup_decodes_entities():
    assert server._strip_markup("<b>Sel &amp; poivre</b>,&nbsp;5 min") == "Sel & poivre, 5 min"


SAUTE = {
    "text": "Faire revenir l'oignon {settings}.",
    "settings": [
        {"mode": "manual", "time": 180, "temperature": "120", "speed": "1", "reverse": False}
    ],
    "ingredients": [{"text": "l'oignon", "ingredient": "1 oignon"}],
}
KNEAD = {
    "text": "Pétrir {settings}.",
    "settings": [{"mode": "dough", "time": 120}],
    "ingredients": [],
}


async def test_generate_accepts_structured_steps(service):
    generated = await call(
        "generate_recipe_structure",
        name="Soupe",
        ingredients=["1 oignon"],
        steps=[
            "1. Éplucher l'oignon.",
            SAUTE,
            {"text": "Pétrir {settings}.", "settings": [{"mode": "dough", "time": 120}]},
        ],
    )
    assert json.loads(generated)["steps"] == ["Éplucher l'oignon.", SAUTE, KNEAD]


@pytest.mark.parametrize(
    "steps",
    [
        [{"text": "Mixer {settings}.", "settings": [{"time": 10, "speed": "12"}]}],
        [{"text": "Mixer {settings}.", "settings": [{"mode": "sous_vide", "time": 10}]}],
        [{"text": "Ajouter le sel.", "ingredients": [{"text": "sel", "ingredient": "sel"}]}],
    ],
)
async def test_generate_rejects_invalid_steps(service, steps):
    with pytest.raises(ToolError):
        await call("generate_recipe_structure", name="Soupe", ingredients=["1 oignon"], steps=steps)


async def test_generate_rejects_steps_the_upload_would_refuse(service):
    step = {"text": "Rice cooker {settings}", "settings": [{"mode": "rice_cooker"}]}
    with pytest.raises(ToolError, match="step 2: 'Rice cooker' is written twice"):
        await call(
            "generate_recipe_structure", name="Riz", ingredients=["riz"], steps=["Rincer.", step]
        )


async def test_generate_works_without_configuration(monkeypatch):
    monkeypatch.setattr(server, "_cookidoo_service", None)
    monkeypatch.setattr(server, "load_cookidoo_settings", Mock(side_effect=ValueError("Missing")))
    generated = await call(
        "generate_recipe_structure", name="Soupe", ingredients=["1 oignon"], steps=[SAUTE]
    )
    assert json.loads(generated)["name"] == "Soupe"


@pytest.fixture
def login(monkeypatch):
    """Mocked Cookidoo.login, behind a real CookidooService."""

    async def slow_login():
        await asyncio.sleep(0.01)

    mocked = AsyncMock(side_effect=slow_login)
    monkeypatch.setattr(Cookidoo, "login", mocked)
    site = CookidooLocalizationConfig(country_code="fr", language="fr-FR")
    monkeypatch.setattr("cookidoo_service.get_localization_options", AsyncMock(return_value=[site]))
    return mocked


async def test_concurrent_first_calls_share_one_login(login):
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x"))
    clients = await asyncio.gather(*(svc.client() for _ in range(3)))
    assert login.await_count == 1
    assert all(client is clients[0] for client in clients)
    assert not svc._session.closed

    assert await svc.login() is not clients[0]  # an explicit login is always a fresh one
    await svc.close()


async def test_logs_in_again_when_the_session_cannot_be_renewed(login, monkeypatch):
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x"))
    first = await svc.client()
    first._logged_in = True
    renew = AsyncMock()
    monkeypatch.setattr(first, "refresh", renew)
    assert await svc.client() is first  # expiring, and renewed
    assert renew.await_count == 1

    renew.side_effect = CookidooRequestException("timeout")
    with pytest.raises(CookidooRequestException):  # a network error is not a refusal
        await svc.client()
    assert login.await_count == 1

    renew.side_effect = CookidooAuthException("Token refresh failed (status 400).")
    assert await svc.client() is not first
    assert login.await_count == 2
    await svc.close()


@pytest.mark.parametrize(
    "query, expected",
    [
        ("?error=invalid_username_password&username=a%40b.c", "rejected the email or password"),
        ("?error=blocked&username=a%40b.c", "https://login.example (blocked)"),
        ("?username=a%40b.c", "https://login.example"),
    ],
)
async def test_refused_login_hides_the_url(login, query, expected):
    prefix = "Login flow redirected off the authentication host: "
    login.side_effect = CookidooAuthException(f"{prefix}https://login.example/page{query}")
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x"))
    with pytest.raises(CookidooAuthException) as raised:
        await svc.client()
    assert expected in str(raised.value)
    assert "username=" not in str(raised.value)
    assert svc._session is None


@pytest.mark.parametrize("update", [False, True])
async def test_saved_recipe_shows_the_written_steps(service, update):
    saved = SimpleNamespace(name="Soupe", id="01ABC", url="https://x")
    service.create_custom_recipe.return_value = service.update_custom_recipe.return_value = saved
    recipe = {"name": "Soupe", "ingredients": ["1 oignon"], "steps": ["Éplucher.", SAUTE]}
    args = {"recipe_json": json.dumps(recipe)}
    if update:
        text = await call("update_custom_recipe", recipe_id="01ABC", **args)
    else:
        text = await call("upload_custom_recipe", **args)
    assert "Recipe ID: 01ABC" in text
    assert text.endswith("1. Éplucher.\n2. Faire revenir l'oignon 3 min/120°C/vitesse 1.")


async def test_copy_recipe(service):
    service.copy_recipe_to_custom.return_value = SimpleNamespace(
        name="Risotto", serving_size=6, id="01NEW", url="https://x"
    )
    text = await call("copy_recipe_to_custom", recipe_id="r59322", servings=6)
    assert "'Risotto' (6 servings)" in text and "Custom recipe ID: 01NEW" in text
    service.copy_recipe_to_custom.assert_awaited_once_with("r59322", 6)

    service.copy_recipe_to_custom.side_effect = http_error(404, "Not Found")
    with pytest.raises(ToolError, match="may not offer this recipe for 5 servings"):
        await call("copy_recipe_to_custom", recipe_id="r59322", servings=5)
    with pytest.raises(ToolError) as raised:
        await call("copy_recipe_to_custom", recipe_id="r59322")
    assert "servings" not in str(raised.value)


async def test_service_copies_with_the_original_servings(monkeypatch):
    api = AsyncMock()
    api.get_recipe_details.return_value = SimpleNamespace(serving_size=4)
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x"))
    monkeypatch.setattr(svc, "client", AsyncMock(return_value=api))
    await svc.copy_recipe_to_custom("r59322")
    await svc.copy_recipe_to_custom("r59322", 2)
    assert [c.args for c in api.add_custom_recipe_from.await_args_list] == [
        ("r59322", 4),
        ("r59322", 2),
    ]


async def test_delete_needs_confirmation(service):
    service.get_custom_recipe.return_value = custom_recipe(["Servir."], ["1 oignon"])
    text = await call("delete_custom_recipe", recipe_id="01ABC")
    assert "Nothing deleted" in text and "'Soupe'" in text
    service.delete_custom_recipe.assert_not_awaited()

    text = await call("delete_custom_recipe", recipe_id="01ABC", confirm=True)
    assert text == "Recipe 'Soupe' (01ABC) deleted."
    service.delete_custom_recipe.assert_awaited_once_with("01ABC")


@pytest.mark.parametrize("recipe_id", ["", "..", "01ABC/../x", "01ABC?x=1"])
async def test_copy_and_delete_refuse_invalid_ids(service, recipe_id):
    with pytest.raises(ToolError, match="Invalid recipe ID"):
        await call("delete_custom_recipe", recipe_id=recipe_id, confirm=True)
    with pytest.raises(ToolError, match="Invalid recipe ID"):
        await call("copy_recipe_to_custom", recipe_id=recipe_id)
    service.get_custom_recipe.assert_not_awaited()
    service.delete_custom_recipe.assert_not_awaited()
    service.copy_recipe_to_custom.assert_not_awaited()


async def test_tool_description_recommends_structured_steps():
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
    description = tools["generate_recipe_structure"].description
    assert "should be a structured step" in description.split("\n\n")[1]
    assert "generate_recipe_structure" in tools["upload_custom_recipe"].description


async def test_get_custom_recipe_round_trips_structured_steps(service):
    steps = ["Éplucher.", Step(**SAUTE), Step(**KNEAD)]
    service.get_custom_recipe.return_value = custom_recipe(steps, ["1 oignon"])
    read = (await call("get_custom_recipe", recipe_id="01ABC")).split("\n\n", 1)[1]
    generated = await call(
        "generate_recipe_structure", name="Soupe", ingredients=["1 oignon"], steps=steps
    )
    assert (
        json.loads(read)["steps"] == json.loads(generated)["steps"] == ["Éplucher.", SAUTE, KNEAD]
    )


async def test_service_reads_raw_steps(monkeypatch):
    raw = {
        "recipeId": "01ABC",
        "recipeContent": {
            "name": "Soupe",
            "ingredients": [{"type": "INGREDIENT", "text": "1 oignon"}],
            "instructions": [{"type": "STEP", "text": "Turbo/0.5 sec/3 fois"}],
            "yield": {"value": 4, "unitText": "portion"},
            "prepTime": 600,
            "totalTime": 1800,
        },
    }
    request = AsyncMock(return_value=raw)
    api = SimpleNamespace(
        _ensure_endpoints=AsyncMock(),
        api_endpoint=URL("https://cookidoo.fr"),
        _path=lambda name: "created-recipes/{language}/{id}",
        localization=CookidooLocalizationConfig(country_code="fr", language="fr-FR"),
        _request_json=request,
    )
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x"))
    monkeypatch.setattr(svc, "client", AsyncMock(return_value=api))
    recipe, steps = await svc.get_custom_recipe("01ABC")
    assert recipe.name == "Soupe"
    assert steps == raw["recipeContent"]["instructions"]
    assert str(request.await_args.args[1]) == "https://cookidoo.fr/created-recipes/fr-FR/01ABC"
    assert "customer-recipe.full" in request.await_args.kwargs["headers"]["ACCEPT"]


async def test_service_sends_settings_in_account_language(monkeypatch):
    api = SimpleNamespace(create_custom_recipe=AsyncMock(), update_custom_recipe=AsyncMock())
    svc = CookidooService(CookidooSettings(email="a@b.c", password="x", language="fr-FR"))
    monkeypatch.setattr(svc, "client", AsyncMock(return_value=api))
    recipe = CustomRecipe(name="Soupe", ingredients=["1 oignon"], steps=["Éplucher.", SAUTE])
    await svc.create_custom_recipe(recipe)
    await svc.update_custom_recipe("01ABC", recipe)
    expected = ["Éplucher.", to_instruction(Step(**SAUTE), "fr-FR")]
    assert expected[1].text == "Faire revenir l'oignon 3 min/120°C/vitesse 1."
    assert api.create_custom_recipe.await_args.args[0].instructions == expected
    assert api.update_custom_recipe.await_args.args[1].instructions == expected


async def test_prompt_accepts_backslashes():
    async with Client(server.mcp) as client:
        result = await client.get_prompt("create_thermomix_recipe", {"dish": r"Tarte \d"})
    assert r'"Tarte \d"' in result.messages[0].content.text


async def test_prompt_inserts_dish():
    async with Client(server.mcp) as client:
        result = await client.get_prompt(
            "create_thermomix_recipe", {"dish": "Risotto", "language": "fr"}
        )
    text = result.messages[0].content.text
    assert '"Risotto"' in text and "[" not in text.splitlines()[2]


def test_settings_from_env(monkeypatch):
    monkeypatch.setattr("cookidoo_service.load_dotenv", lambda: None)
    monkeypatch.setenv("COOKIDOO_EMAIL", "a@b.c")
    monkeypatch.setenv("COOKIDOO_PASSWORD", "x")
    monkeypatch.setenv("COOKIDOO_DEVICE", "tm7")
    assert load_cookidoo_settings().device.value == "TM7"

    monkeypatch.setenv("COOKIDOO_DEVICE", "TM99")
    with pytest.raises(ValueError, match="COOKIDOO_DEVICE"):
        load_cookidoo_settings()

    monkeypatch.delenv("COOKIDOO_PASSWORD")
    with pytest.raises(ValueError, match="Missing"):
        load_cookidoo_settings()
