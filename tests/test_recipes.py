"""Recipe creation and deletion (mocked, no credentials needed).

Fixtures were captured on 2026-12-14 from a throwaway account:

- add_recipe_request.txt: the addFood request Cronometer's web recipe editor
  sent for "MCP test | recipe" (2 large eggs = 100 g, 100 g rolled oats,
  2 servings). Its session nonce is replaced by a dummy.
- add_recipe_response.txt: the server's reply to create_recipe() making
  "MCP client test" (recipe id 89985393).
- recipe_ingredients.json: FOOD_URL responses for the two ingredients.
"""

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

from cronometer_mcp.client import (
    CronometerClient,
    _gwt_escape,
    _gwt_number,
    build_add_recipe_body,
)

FIXTURES = Path(__file__).parent / "fixtures"
CAPTURED = (FIXTURES / "add_recipe_request.txt").read_text().strip()
RESPONSE = (FIXTURES / "add_recipe_response.txt").read_text().strip()
FOODS = {int(k): v for k, v in
         json.loads((FIXTURES / "recipe_ingredients.json").read_text()).items()}
EGG, OATS = 1234, 464877
USAGE_TEMPLATE = ('//OK[0,{n},0,0,1,'
                  '["com.cronometer.shared.foods.models.FoodUsage/734642561"],0,7]')


def captured_nutrients() -> list[tuple[int, float]]:
    """(id, amount) pairs in the captured request, in its order."""
    f = CAPTURED.split("|")
    return [(int(f[i + 1]), float(f[i + 3])) for i in range(len(f) - 5)
            if f[i] == "23" and f[i + 2] == "24" and f[i + 1] == f[i + 4]]


def build(**kw):
    args = dict(gwt_header="HDR", nonce="NONCE", user_id="42", name="R",
                servings=1, ingredients=[{"food_source_id": 1, "grams": 10,
                                          "measure_id": 5}],
                nutrients=[(208, 1.5)])
    args.update(kw)
    return build_add_recipe_body(**args)


@pytest.fixture
def client():
    c = CronometerClient(username="test@example.com", password="testpass")
    c._authenticated = True
    c.nonce, c.user_id, c.gwt_header = "NONCE", "18111351", "HDR"
    return c


class TestBuildBody:
    def test_reproduces_web_app_request_byte_for_byte(self):
        f = CAPTURED.split("|")
        nutrients = captured_nutrients()
        assert len(nutrients) == 97
        body = build_add_recipe_body(
            gwt_header=f[4], nonce=f[11], user_id="18111351",
            name="MCP test | recipe", servings=2,
            ingredients=[
                {"food_source_id": EGG, "grams": 100, "measure_id": 3773},
                {"food_source_id": OATS, "grams": 100, "measure_id": 1073268,
                 "translation_id": 2925767},
            ],
            nutrients=nutrients,
        )
        assert body == CAPTURED

    @pytest.mark.parametrize("k", [1, 3])
    def test_back_references_follow_ingredient_count(self, k):
        ings = [{"food_source_id": i + 1, "grams": 10, "measure_id": 5} for i in range(k)]
        body = build(ingredients=ings, nutrients=[(208, 1), (203, 2)])
        assert f"|20|17|0|-{9 + k}|{10 * k}|" in body
        assert f"|19|17|0|-{9 + k}|1|" in body
        assert "|23|208|24|1|208|25|0|23|203|24|2|203|" + f"-{19 + k}|" in body
        assert body.count("|12|10|") == k

    def test_name_is_escaped_and_never_substituted(self):
        body = build(name="a|b\\c {user_id} {nonce}")
        assert "|a\\!b\\\\c {user_id} {nonce}|" in body
        # The string table still has 36 entries.
        assert body.split("|")[2] == "36"

    def test_number_format(self):
        assert _gwt_number(2.0) == "2"
        assert _gwt_number(200) == "200"
        assert _gwt_number(58.7925) == "58.7925"
        assert _gwt_number(0.30500000000000005) == "0.30500000000000005"

    @pytest.mark.parametrize("x", [math.nan, math.inf, -math.inf])
    def test_number_rejects_non_finite(self, x):
        with pytest.raises(ValueError):
            _gwt_number(x)

    def test_escape(self):
        assert _gwt_escape("x|y\\z\x00") == "x\\!y\\\\z\\0"


class TestCreateRecipe:
    def run(self, client, ingredients, name="MCP client test", servings=2,
            foods=FOODS, response=RESPONSE):
        sent = []

        def post(body):
            sent.append(body)
            return response

        def rest(url, params=None):
            return foods[int(url.rsplit("/", 1)[1])]

        with patch.object(client, "_rest_get_json", side_effect=rest), \
                patch.object(client, "_gwt_post", side_effect=post):
            result = client.create_recipe(name, servings, ingredients)
        return result, sent

    def test_totals_match_what_the_web_app_sent(self, client):
        result, sent = self.run(client, [
            {"food_source_id": EGG, "grams": 100},
            {"food_source_id": OATS, "grams": 100},
        ])
        f = sent[0].split("|")
        mine = {int(f[i + 1]): float(f[i + 3]) for i in range(len(f) - 5)
                if f[i] == "23" and f[i + 2] == "24" and f[i + 1] == f[i + 4]}
        web = dict(captured_nutrients())
        # Every value the web app sent matches; the extra ids it leaves out
        # are dropped by the server (a 155-id request was stored as 97).
        assert set(web) <= set(mine)
        for nid, amount in web.items():
            assert math.isclose(mine[nid], amount, rel_tol=1e-9, abs_tol=1e-9), nid
        assert result["recipe_id"] == 89985393
        assert result["total_grams"] == 200
        assert [i["name"] for i in result["ingredients"]] == [
            FOODS[EGG]["name"], FOODS[OATS]["name"]]

    def test_scales_by_grams_and_uses_gram_measure(self, client):
        _, sent = self.run(client, [
            {"food_source_id": EGG, "grams": 50},
            {"food_source_id": OATS, "grams": 25.5},
        ], servings=3)
        body = sent[0]
        egg_g = next(m["id"] for m in FOODS[EGG]["measures"] if m["name"] == "g")
        assert f"|12|50|{EGG}|A|{egg_g}|0|" in body
        assert f"|12|25.5|{OATS}|A|1073268|0|" in body
        assert "|19|17|0|-11|3|" in body and "|20|17|0|-11|75.5|" in body
        kcal = 143 * 0.5 + 379 * 0.255
        assert f"|23|208|24|{_gwt_number(kcal)}|208|" in body

    @pytest.mark.parametrize("name, servings, ingredients", [
        ("", 2, [{"food_source_id": EGG, "grams": 1}]),
        ("   ", 2, [{"food_source_id": EGG, "grams": 1}]),
        ("x", 0, [{"food_source_id": EGG, "grams": 1}]),
        ("x", -1, [{"food_source_id": EGG, "grams": 1}]),
        ("x", True, [{"food_source_id": EGG, "grams": 1}]),
        ("x", "2", [{"food_source_id": EGG, "grams": 1}]),
        ("x", 2, []),
        ("x", 2, [{"food_source_id": EGG, "grams": 0}]),
        ("x", 2, [{"food_source_id": EGG, "grams": float("nan")}]),
        ("x", 2, [{"food_source_id": EGG, "grams": True}]),
        ("x", 2, [{"food_source_id": "1234", "grams": 1}]),
        ("x", 2, [{"food_source_id": True, "grams": 1}]),
        ("x", 2, [{"grams": 1}]),
        ("x", math.nan, [{"food_source_id": EGG, "grams": 1}]),
        ("x", math.inf, [{"food_source_id": EGG, "grams": 1}]),
        ("x", 2, [{"food_source_id": EGG, "grams": math.nan}]),
        ("x", 2, ["1234"]),
    ])
    def test_rejects_bad_input_before_any_request(self, client, name, servings, ingredients):
        with patch.object(client, "_rest_get_json") as rest, \
                patch.object(client, "_gwt_post") as post:
            with pytest.raises(ValueError):
                client.create_recipe(name, servings, ingredients)
        rest.assert_not_called()
        post.assert_not_called()

    @pytest.mark.parametrize("food", [
        {"id": 7, "nutrients": None, "measures": []},
        {"id": 7, "nutrients": [{"id": 208, "amount": "1"}], "measures": []},
        {"id": 7, "nutrients": [{"id": True, "amount": 1}], "measures": []},
        {"id": 7, "nutrients": [], "measures": [], "defaultMeasureId": 5},
        {"id": 7, "nutrients": [{"id": 208, "amount": math.nan}], "measures": [], "defaultMeasureId": 5},
        {"id": 7, "nutrients": [{"id": 208, "amount": math.inf}], "measures": [], "defaultMeasureId": 5},
        {"id": 7, "nutrients": [{"id": 208, "amount": 1}], "measures": [], "defaultMeasureId": None},
        # A valid food, but not the one asked for (foreign measure and values).
        {"id": 999, "nutrients": [{"id": 208, "amount": 900}],
         "measures": [{"id": 77, "name": "g", "value": 1}]},
        [],
    ])
    def test_malformed_food_is_not_saved(self, client, food):
        with pytest.raises(ValueError):
            self.run(client, [{"food_source_id": 7, "grams": 1}], foods={7: food})

    def test_unreadable_response_gives_no_id(self, client):
        result, _ = self.run(client, [{"food_source_id": EGG, "grams": 1}],
                             response="//OK[1,2,3,[\"x\"],0,7]")
        assert result["recipe_id"] is None


class TestParseAddRecipe:
    def test_reads_id(self):
        assert CronometerClient._parse_add_recipe(RESPONSE, "MCP client test") == 89985393

    @pytest.mark.parametrize("raw", ["//OK[]", "//OK[[],0,7]", "//OKnot json", "//OK{}"])
    def test_garbage_gives_none(self, raw):
        assert CronometerClient._parse_add_recipe(raw, "x") is None

    def test_other_name_gives_none(self):
        assert CronometerClient._parse_add_recipe(RESPONSE, "another recipe") is None


SOUP = {"id": 99, "foodType": "RECIPE", "owner": 18111351, "name": "Soup",
        "retired": False}


class TestDeleteRecipe:
    def run(self, client, food, recipe_id=99, usage=None):
        sent = []

        def post(body):
            sent.append(body)
            if "|getFoodUsage|" in body:
                return usage or USAGE.format(n=0)
            return "//OK[[],0,7]"

        with patch.object(client, "_rest_get_json", return_value=food), \
                patch.object(client, "_gwt_post", side_effect=post):
            name = client.delete_recipe(recipe_id)
        return name, sent

    def test_deletes_own_recipe(self, client):
        name, sent = self.run(client, SOUP)
        assert name == "Soup"
        assert "|getFoodUsage|" in sent[0] and sent[0].endswith("|18111351|99|")
        body = sent[1]
        assert "|deleteFood|" in body and body.endswith("|NONCE|1|2|3|4|2|5|6|7|99|")
        assert len(sent) == 2

    @pytest.mark.parametrize("food", [
        {**SOUP, "foodType": "FOOD"},
        {**SOUP, "foodType": "MEAL"},
        {**SOUP, "owner": 0},
        {**SOUP, "owner": 5},
        {**SOUP, "id": 98},          # the response is for another food
        {k: v for k, v in SOUP.items() if k != "id"},
        {**SOUP, "retired": True},   # replaced by an edit; its entries use it
        {**SOUP, "meal": True},      # a meal is stored as a RECIPE with meal=true
        [],
    ])
    def test_refuses_anything_else(self, client, food):
        with patch.object(client, "_rest_get_json", return_value=food), \
                patch.object(client, "_gwt_post") as post:
            with pytest.raises(ValueError):
                client.delete_recipe(99)
        post.assert_not_called()

    @pytest.mark.parametrize("usage", [USAGE_TEMPLATE.format(n=1), "//OK[[],0,7]"])
    def test_refuses_logged_recipe(self, client, usage):
        with pytest.raises(ValueError, match="logged"):
            self.run(client, SOUP, usage=usage)

    @pytest.mark.parametrize("rid", [0, -1, True, "99"])
    def test_rejects_bad_id(self, client, rid):
        with patch.object(client, "_rest_get_json") as rest:
            with pytest.raises(ValueError):
                client.delete_recipe(rid)
        rest.assert_not_called()


# Measures of a saved recipe as FOOD_URL returns them (Vegan Chili, 2026-12-14).
RECIPE_FOOD = {"id": 89985393, "foodType": "RECIPE", "measures": [
    {"id": 337858363, "name": "g", "value": 2246.0},
    {"id": 337858362, "name": "Serving", "value": 4.0},
    {"id": 337858361, "name": "full recipe", "value": 1.0},
]}


class TestRecipeFoodId:
    """Logging a recipe by weight needs its "g" unit as food_id.

    Live 2026-12-14: food_id = the "full recipe" unit search returns logged
    561.5 g as "561.50 full recipe" at 0 kcal; the "g" unit logged 561.5 g at
    800.75 kcal, the same as one 4th of the recipe.
    """

    def test_create_returns_gram_unit_and_serving_weight(self, client):
        foods = dict(FOODS)
        foods[89985393] = RECIPE_FOOD
        result, _ = TestCreateRecipe().run(client, [
            {"food_source_id": EGG, "grams": 100},
            {"food_source_id": OATS, "grams": 50},
        ], servings=2, foods=foods)
        assert result["food_id"] == 337858363
        assert result["serving_grams"] == 75

    def test_create_still_succeeds_without_gram_unit(self, client):
        # The recipe is saved before the lookup; a failed lookup is no error.
        result, _ = TestCreateRecipe().run(
            client, [{"food_source_id": EGG, "grams": 100}], servings=3)
        assert result["recipe_id"] == 89985393
        assert result["food_id"] is None
        assert result["serving_grams"] == 33.33

    def test_gram_unit(self, client):
        with patch.object(client, "_rest_get_json", return_value=RECIPE_FOOD):
            assert client.recipe_gram_unit(89985393) == 337858363

    @pytest.mark.parametrize("food", [
        {"measures": [{"id": 1, "name": "Serving"}]},
        {"measures": [{"id": True, "name": "g"}]},
        {"measures": None},
        [],
    ])
    def test_no_gram_unit_raises(self, client, food):
        with patch.object(client, "_rest_get_json", return_value=food):
            with pytest.raises(ValueError):
                client.recipe_gram_unit(1)

    def test_tool(self):
        from cronometer_mcp import server
        fake = type("C", (), {"recipe_gram_unit": lambda self, rid: 337858363})()
        with patch.object(server, "_get_client", return_value=fake):
            out = json.loads(server.get_recipe_food_id(89985393))
        assert out == {"status": "success", "recipe_id": 89985393, "food_id": 337858363}


# ---------------------------------------------------------------------------
# edit_recipe
#
# edit_recipe_request.txt: the editFood request the web recipe editor sent on
# 2026-12-14 to rename "MCP edit test" to "MCP edit test 2" and change its
# servings 2 -> 3 (egg 100 g + oats 100 g). Session nonce replaced.
# edit_recipe_food.json: FOOD_URL for that recipe right after that save.
# ---------------------------------------------------------------------------

from cronometer_mcp.client import _gwt_long, build_edit_recipe_body  # noqa: E402

EDIT_CAPTURED = (FIXTURES / "edit_recipe_request.txt").read_text().strip()
EDIT_FOOD = json.loads((FIXTURES / "edit_recipe_food.json").read_text())
RID = 89987076


def edit_nutrients(body: str) -> dict[int, float]:
    f = body.split("|")
    return {int(f[i + 1]): float(f[i + 3]) for i in range(len(f) - 5)
            if f[i] == "22" and f[i + 2] == "23" and f[i + 1] == f[i + 4]}


class TestBuildEditBody:
    def test_reproduces_web_app_request_byte_for_byte(self):
        f = EDIT_CAPTURED.split("|")
        order = [(int(f[i + 1]), float(f[i + 3])) for i in range(len(f) - 5)
                 if f[i] == "22" and f[i + 2] == "23" and f[i + 1] == f[i + 4]]
        assert len(order) == 97
        body = build_edit_recipe_body(
            gwt_header=f[4], nonce=f[10], user_id="18111351", recipe_id=RID,
            name="MCP edit test 2", servings=3, serving_name="Serving",
            measure_ids={"g": 337861830, "serving": 337861829, "full": 337861828},
            default_measure_id=337861828, translation_id=99962532,
            last_modified=1797265666000,
            ingredients=[
                {"food_source_id": EGG, "grams": 100, "measure_id": 3776, "id": 484631122},
                {"food_source_id": OATS, "grams": 100, "measure_id": 1073268,
                 "id": 484631123},
            ],
            nutrients=order,
        )
        assert body == EDIT_CAPTURED

    @pytest.mark.parametrize("n, s", [
        (0, "A"), (63, "_"), (64, "BA"),
        (484631122, "c4uJS"), (1797265666000, "aJ1Ya_Q"),  # from the capture
    ])
    def test_gwt_long(self, n, s):
        assert _gwt_long(n) == s

    @pytest.mark.parametrize("n", [-1, True, 1.5])
    def test_gwt_long_rejects(self, n):
        with pytest.raises(ValueError):
            _gwt_long(n)

    def test_names_escaped_last(self):
        body = build_edit_recipe_body(
            gwt_header="H", nonce="N", user_id="1", recipe_id=2, name="a|{nonce}",
            servings=1, serving_name="bowl|{name}", measure_ids={"g": 3, "serving": 4, "full": 5},
            default_measure_id=5, translation_id=6, last_modified=7,
            ingredients=[{"food_source_id": 8, "grams": 9, "measure_id": 10}],
            nutrients=[(208, 1)])
        assert "|bowl\\!{name}|full recipe|" in body
        assert "|a\\!{nonce}|com.cronometer.shared.foods.FoodType" in body
        assert body.split("|")[2] == "35"


USAGE = USAGE_TEMPLATE
COPY_ID = 89985393  # the id in add_recipe_response.txt


def copy_food(name="MCP edit test 2", servings=4.0, serving_name="Serving",
              ingredients=((EGG, 100.0), (OATS, 100.0)), **over):
    """FOOD_URL's answer for the copy addFood saved: what _replace_recipe checks."""
    g, serving, full = RECIPE_FOOD["measures"]
    return {**RECIPE_FOOD, "owner": 18111351, "name": name, "retired": False,
            "measures": [g, {**serving, "name": serving_name, "value": servings}, full],
            "ingredients": None if ingredients is None else
            [{"foodId": f, "grams": w} for f, w in ingredients],
            **over}


class TestEditRecipe:
    def run(self, client, food=EDIT_FOOD, extra_foods=None, in_use=False,
            add_response=None, reread=None, copy=None, **changes):
        foods = dict(FOODS)
        foods.update(extra_foods or {})
        foods[RID] = food
        name = changes.get("name") or "MCP edit test 2"
        if copy is None:
            serving = next(m for m in food["measures"]
                           if m["name"] not in ("g", "full recipe"))
            ings = changes.get("ingredients")
            copy = copy_food(
                name.strip(), changes.get("servings", serving["value"]), serving["name"],
                [(i["food_source_id"], i["grams"]) for i in ings] if ings else
                [(i["foodId"], i["grams"]) for i in food["ingredients"]])
        foods[COPY_ID] = copy
        fetched, sent = [], []

        def rest(url, params=None):
            fid = int(url.rsplit("/", 1)[1])
            fetched.append(fid)
            if fid == RID and fetched.count(RID) > 1 and reread is not None:
                return reread
            return foods[fid]

        def post(body):
            sent.append(body)
            if "|getFoodUsage|" in body:
                return USAGE.format(n=1 if in_use else 0)
            if "|addFood|" in body:
                return add_response or RESPONSE.replace('"MCP client test"',
                                                        json.dumps(name.strip()))
            return "//OK[[],0,7]"

        with patch.object(client, "_rest_get_json", side_effect=rest), \
                patch.object(client, "_gwt_post", side_effect=post):
            result = client.edit_recipe(RID, **changes)
        return result, sent, fetched

    def test_servings_only_keeps_everything_else(self, client):
        result, sent, fetched = self.run(client, servings=4)
        # No ingredient lookups (nutrients are kept); a re-read before saving.
        assert fetched == [RID, RID]
        assert "|getFoodUsage|" in sent[0] and sent[0].endswith("|18111351|89987076|")
        assert len(sent) == 2
        body = sent[1]
        assert "|editFood|" in body
        assert "|7|0|0|9|0|0|10|0|89987076|9|2|" in body
        assert "|11|100|1234|c4uJS|3776|0|11|100|464877|c4uJT|1073268|0|" in body
        assert f"|12|1|{_gwt_long(EDIT_FOOD['lastModified'])}|13|337861828|" in body
        assert "|0|337861829|0|18|16|0|-11|4|" in body
        assert "|0|337861830|0|15|16|0|17|3|200|" in body
        assert "|MCP edit test 2|" in body and "|34|99962532|35|1|18111351|" in body
        stored = {n["id"]: n["amount"] for n in EDIT_FOOD["nutrients"]}
        assert edit_nutrients(body) == stored
        assert result["servings"] == 4 and result["serving_grams"] == 50
        assert result["food_id"] == 337861830

    def test_rename_only(self, client):
        result, sent, _ = self.run(client, name="  Chili v2 ")
        assert "|Chili v2|" in sent[1] and "|0|337861829|0|18|16|0|-11|3|" in sent[1]
        assert result["name"] == "Chili v2"

    def test_new_ingredient_list_recomputes_and_keeps_saved_entries(self, client):
        new = {"id": 7, "name": "Thing", "defaultMeasureId": 71,
               "nutrients": [{"id": 208, "amount": 100}],
               "measures": [{"id": 70, "name": "g", "value": 1}]}
        result, sent, fetched = self.run(
            client, extra_foods={7: new},
            ingredients=[{"food_source_id": OATS, "grams": 50},
                         {"food_source_id": 7, "grams": 30}])
        assert fetched == [RID, OATS, 7, RID]
        body = sent[1]
        # Oats keeps its saved id and display unit; the egg is gone; Thing is new.
        assert "|9|2|11|50|464877|c4uJT|1073268|0|11|30|7|A|70|0|12|1|" in body
        assert f"|{EGG}|" not in body
        # Two ingredients: back references 9+2 and 19+2, as in the capture.
        assert "|18|16|0|-11|" in body and "|-21|" in body
        assert "|0|337861830|0|15|16|0|17|3|80|" in body
        assert math.isclose(edit_nutrients(body)[208], 379 * 0.5 + 100 * 0.3)
        assert [i["name"] for i in result["ingredients"]] == [FOODS[OATS]["name"], "Thing"]
        assert result["total_grams"] == 80

    def test_same_food_twice_reuses_one_saved_entry(self, client):
        _, sent, _ = self.run(client, ingredients=[{"food_source_id": EGG, "grams": 10},
                                                   {"food_source_id": EGG, "grams": 20}])
        assert "|11|10|1234|c4uJS|3776|0|11|20|1234|A|" in sent[1]

    @pytest.mark.parametrize("patch_food", [
        {"foodType": "FOOD"},
        {"owner": 1},
        {"comments": "stir well"},
        {"barcodes": ["123"]},
        {"foodTags": ["x"]},
        {"category": 5},
        {"properties": {"advancedServingSize": "true"}},
        {"labelType": "CANADIAN"},
        {"translations": []},
        {"translations": [{"name": "x", "languageCode": "de", "translationId": 1}]},
        {"measures": EDIT_FOOD["measures"][:2]},
        {"measures": EDIT_FOOD["measures"] + [{"id": 9, "name": "bowl", "value": 2}]},
        {"measures": [{**EDIT_FOOD["measures"][0], "name": "kg"}] + EDIT_FOOD["measures"][1:]},
        {"lastModified": None},
        {"ingredients": []},
        {"ingredients": [{"id": 1, "foodId": 2, "grams": "5", "measureId": 3,
                          "translationId": 0}]},
        {"nutrients": [{"id": 208, "amount": None}]},
        {"nutrients": []},
        {"nutrients": [{"id": 208, "amount": math.nan, "type": "PRIMARY"}]},
        {"nutrients": [{"id": 208, "amount": 1, "type": "ALTERNATIVE"}]},
        {"ingredients": [{"id": 1, "foodId": 2, "grams": math.inf, "measureId": 3,
                          "translationId": 0}]},
        {"meal": True},
        {"source": "USDA"},
        {"sourceReference": "x"},
        {"measures": [{**EDIT_FOOD["measures"][0], "translations": [{"name": "Gramm"}]}]
         + EDIT_FOOD["measures"][1:]},
        {"measures": [{**EDIT_FOOD["measures"][0], "amount": 2.0}] + EDIT_FOOD["measures"][1:]},
        {"measures": [{**EDIT_FOOD["measures"][0], "type": "Weight"}]
         + EDIT_FOOD["measures"][1:]},
        {"measures": [{**EDIT_FOOD["measures"][0], "derivable": True}]
         + EDIT_FOOD["measures"][1:]},
        {"measures": EDIT_FOOD["measures"][:1] + [{**EDIT_FOOD["measures"][1], "value": math.inf}]
         + EDIT_FOOD["measures"][2:]},
        {"measures": EDIT_FOOD["measures"][:2] + [{**EDIT_FOOD["measures"][2], "value": 2.0}]},
    ])
    def test_refuses_recipes_it_cannot_save_back(self, client, patch_food):
        with pytest.raises(ValueError, match="Recipe 89987076"):
            self.run(client, food={**EDIT_FOOD, **patch_food}, servings=4)

    def test_refusal_sends_nothing(self, client):
        with patch.object(client, "_rest_get_json",
                          return_value={**EDIT_FOOD, "comments": "x"}), \
                patch.object(client, "_gwt_post") as post:
            with pytest.raises(ValueError):
                client.edit_recipe(RID, servings=4)
        post.assert_not_called()

    @pytest.mark.parametrize("args", [
        {},
        {"name": ""},
        {"name": 5},
        {"servings": 0},
        {"servings": True},
        {"ingredients": []},
        {"ingredients": [{"food_source_id": EGG, "grams": -1}]},
    ])
    def test_rejects_bad_input_before_any_request(self, client, args):
        with patch.object(client, "_rest_get_json") as rest, \
                patch.object(client, "_gwt_post") as post:
            with pytest.raises(ValueError):
                client.edit_recipe(RID, **args)
        rest.assert_not_called()
        post.assert_not_called()

    @pytest.mark.parametrize("rid", [0, True, "1"])
    def test_rejects_bad_id(self, client, rid):
        with pytest.raises(ValueError):
            client.edit_recipe(rid, servings=2)

    def test_response_for_another_food_is_refused(self, client):
        with pytest.raises(ValueError, match="Recipe 89987076"):
            self.run(client, food={**EDIT_FOOD, "id": 5}, servings=4)

    @pytest.mark.parametrize("in_use", [False, True])
    def test_changed_since_read_saves_nothing(self, client, in_use):
        later = {**EDIT_FOOD, "lastModified": EDIT_FOOD["lastModified"] + 1000}
        with pytest.raises(RuntimeError, match="changed"):
            _, sent, _ = self.run(client, reread=later, in_use=in_use, servings=4)

    @pytest.mark.parametrize("in_use", [False, True])
    @pytest.mark.parametrize("over", [{"id": 5}, {"foodType": "FOOD"}])
    def test_reread_for_another_food_saves_nothing(self, client, in_use, over):
        with pytest.raises(RuntimeError, match="changed"):
            self.run(client, reread={**EDIT_FOOD, **over}, in_use=in_use, servings=4)

    def test_ingredient_response_for_another_food_is_refused(self, client):
        new = {"id": 999, "nutrients": [{"id": 208, "amount": 900}],
               "measures": [{"id": 77, "name": "g", "value": 1}]}
        with pytest.raises(ValueError, match="Food 7"):
            self.run(client, extra_foods={7: new},
                     ingredients=[{"food_source_id": 7, "grams": 30}])

    def test_changed_since_read_sends_no_write(self, client):
        later = {**EDIT_FOOD, "lastModified": EDIT_FOOD["lastModified"] + 1000}
        sent = []

        def rest(url, params=None):
            sent.append(("get", url))
            return EDIT_FOOD if len(sent) == 1 else later

        def post(body):
            sent.append(("post", body))
            return USAGE.format(n=1)

        with patch.object(client, "_rest_get_json", side_effect=rest), \
                patch.object(client, "_gwt_post", side_effect=post):
            with pytest.raises(RuntimeError):
                client.edit_recipe(RID, servings=4)
        posts = [b for kind, b in sent if kind == "post"]
        assert not any("|editFood|" in b or "|addFood|" in b or "|retireFood|" in b
                       for b in posts)

    def test_tool(self):
        from cronometer_mcp import server
        calls = []

        class Fake:
            def edit_recipe(self, rid, **kw):
                calls.append((rid, kw))
                return {"recipe_id": rid}

        with patch.object(server, "_get_client", return_value=Fake()):
            out = json.loads(server.edit_recipe(RID, servings=4))
        assert out == {"status": "success", "recipe": {"recipe_id": RID}}
        assert calls == [(RID, {"name": None, "servings": 4, "ingredients": None,
                                "update_logged_entries": False})]


class TestEditLoggedRecipe:
    """update_logged_entries, as the web app's "Update old entries?" prompt.

    Seen live 2026-12-14: Yes sends editFood (the logged entry changed: 100 g
    of a 100 g recipe became 200 g / 522 kcal when the recipe doubled); No
    sends addFood for the edited copy, then retireFood(old, new), and the
    logged entry kept its old values.
    """

    run = TestEditRecipe.run

    def test_logged_recipe_is_copied_and_old_one_retired_by_default(self, client):
        result, sent, _ = self.run(client, in_use=True, servings=4)
        assert ["|getFoodUsage|" in sent[0], "|addFood|" in sent[1],
                "|retireFood|" in sent[2], len(sent)] == [True, True, True, 3]
        assert sent[2].endswith(f"|1|2|3|4|3|5|6|6|7|{RID}|{COPY_ID}|")
        copy = sent[1]
        # The copy carries the edit and the kept ingredients' display units,
        # but none of the old recipe's saved ids.
        assert "|19|17|0|-11|4|" in copy and "|20|17|0|-11|200|" in copy
        assert "|12|100|1234|A|3776|0|12|100|464877|A|1073268|0|" in copy
        assert "c4uJS" not in copy
        stored = {n["id"]: n["amount"] for n in EDIT_FOOD["nutrients"]}
        assert add_body_nutrients(copy) == stored
        assert result["recipe_id"] == COPY_ID
        assert result["replaced_recipe_id"] == RID
        assert result["food_id"] == 337858363  # the copy's own g unit
        assert result["logged_entries_updated"] is False

    def test_update_logged_entries_edits_in_place(self, client):
        result, sent, _ = self.run(client, in_use=True, servings=4,
                                   update_logged_entries=True)
        assert len(sent) == 1 and "|editFood|" in sent[0]  # no usage check needed
        assert result["recipe_id"] == RID and result["logged_entries_updated"] is True
        assert "replaced_recipe_id" not in result

    def test_unlogged_recipe_is_edited_in_place(self, client):
        result, sent, _ = self.run(client, in_use=False, servings=4)
        assert "|editFood|" in sent[1] and len(sent) == 2
        assert result["recipe_id"] == RID and result["logged_entries_updated"] is True

    def test_custom_serving_name_survives_the_copy(self, client):
        food = json.loads(json.dumps(EDIT_FOOD))
        food["measures"][1]["name"] = "bowl|{name}"
        _, sent, _ = self.run(client, food=food, in_use=True, servings=4)
        assert "Measure$Type/2365167904|bowl\\!{name}|g|" in sent[1]

    def test_unreadable_copy_id_does_not_retire(self, client):
        with pytest.raises(RuntimeError, match="was not retired"):
            self.run(client, in_use=True, servings=4, add_response="//OK[[],0,7]")

    @pytest.mark.parametrize("copy", [
        copy_food("Other"),
        copy_food(owner=5),
        copy_food(retired=True),
        copy_food(id=1),
        copy_food(foodType="FOOD"),
        [],
        # Same name and owner, but not what was just saved: another recipe.
        copy_food(servings=3.0),
        copy_food(serving_name="bowl"),
        copy_food(ingredients=((EGG, 100.0),)),
        copy_food(ingredients=((EGG, 100.0), (OATS, 50.0))),
        copy_food(ingredients=((OATS, 100.0), (EGG, 100.0))),
        copy_food(ingredients=None),
    ])
    def test_unconfirmed_copy_id_does_not_retire(self, client, copy):
        # A parsed id that does not read back as the new recipe (the response
        # layout shifted onto some other id) must never reach retireFood.
        with pytest.raises(RuntimeError, match="was not retired") as e:
            self.run(client, in_use=True, servings=4, copy=copy)
        assert "MCP edit test 2" in str(e.value)

    def test_copy_id_equal_to_old_id_does_not_retire(self, client):
        response = RESPONSE.replace('"MCP client test"', '"MCP edit test 2"').replace(
            str(COPY_ID), str(RID))
        sent = []

        def post(body):
            sent.append(body)
            if "|getFoodUsage|" in body:
                return USAGE.format(n=1)
            return response

        with patch.object(client, "_rest_get_json", return_value=EDIT_FOOD), \
                patch.object(client, "_gwt_post", side_effect=post):
            with pytest.raises(RuntimeError, match="was not retired"):
                client.edit_recipe(RID, servings=4)
        assert not any("|retireFood|" in b for b in sent)

    def test_failed_retire_says_old_recipe_state_is_unknown(self, client):
        copy = copy_food()

        def rest(url, params=None):
            return copy if url.endswith(f"/{COPY_ID}") else EDIT_FOOD

        def post(body):
            if "|getFoodUsage|" in body:
                return USAGE.format(n=1)
            if "|addFood|" in body:
                return RESPONSE.replace('"MCP client test"', '"MCP edit test 2"')
            raise RuntimeError("GWT-RPC call failed")

        with patch.object(client, "_rest_get_json", side_effect=rest), \
                patch.object(client, "_gwt_post", side_effect=post):
            with pytest.raises(RuntimeError, match=f"new recipe {COPY_ID}.*{RID}") as e:
                client.edit_recipe(RID, servings=4)
        msg = str(e.value)
        assert "may" in msg and "get_food" in msg and "Both now exist" not in msg

    def test_retired_recipe_is_refused(self, client):
        with pytest.raises(ValueError, match="retired"):
            self.run(client, food={**EDIT_FOOD, "retired": True}, servings=4)

    @pytest.mark.parametrize("value", [None, 1, "false"])
    def test_flag_must_be_bool(self, client, value):
        with patch.object(client, "_rest_get_json") as rest:
            with pytest.raises(ValueError):
                client.edit_recipe(RID, servings=4, update_logged_entries=value)
        rest.assert_not_called()


def add_body_nutrients(body: str) -> dict[int, float]:
    """Nutrient totals in an addFood body."""
    f = body.split("|")
    return {int(f[i + 1]): float(f[i + 3]) for i in range(len(f) - 5)
            if f[i] == "23" and f[i + 2] == "24" and f[i + 1] == f[i + 4]}


class TestParseFoodUsage:
    @pytest.mark.parametrize("raw, used", [
        (USAGE.format(n=1), True),     # one serving in the diary (live)
        (USAGE.format(n=0), False),    # never logged (live)
        ('//OK[3,0,0,0,1,["com.cronometer.shared.foods.models.FoodUsage/1"],0,7]', True),
        ("//OK[[],0,7]", True),        # unrecognised: assume in use
        ('//OK[0,0,0,0,1,["x"],0,7]', True),
        ('//OK[0,0,0,1,["com.cronometer.shared.foods.models.FoodUsage/1"],0,7]', True),
        ("//OKnope", True),
    ])
    def test_parse(self, raw, used):
        assert CronometerClient._parse_food_usage(raw) is used
