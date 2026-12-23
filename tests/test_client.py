"""Tests for the Cronometer client (mocked, no credentials needed)."""

from collections import namedtuple

import pytest
import requests
from unittest.mock import patch, MagicMock
from datetime import date

from cronometer_mcp.client import CronometerClient, EXPORT_TYPES, UNIVERSAL_MEASURE_ID


@pytest.fixture
def client():
    """Create a client with dummy credentials."""
    return CronometerClient(username="test@example.com", password="testpass")


class TestClientInit:
    def test_creates_with_explicit_creds(self):
        c = CronometerClient(username="a@b.com", password="pw")
        assert c.username == "a@b.com"
        assert c.password == "pw"
        assert not c._authenticated

    def test_raises_without_creds(self):
        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(ValueError, match="credentials required"):
                CronometerClient()

    def test_reads_env_vars(self):
        env = {"CRONOMETER_USERNAME": "env@test.com", "CRONOMETER_PASSWORD": "envpw"}
        with patch.dict("os.environ", env, clear=True):
            c = CronometerClient()
            assert c.username == "env@test.com"
            assert c.password == "envpw"

    def test_custom_gwt_values(self):
        c = CronometerClient(
            username="a@b.com", password="pw",
            gwt_permutation="CUSTOM_PERM",
            gwt_header="CUSTOM_HDR",
        )
        assert c.gwt_permutation == "CUSTOM_PERM"
        assert c.gwt_header == "CUSTOM_HDR"


class TestCookieValue:
    """_cookie_value must survive duplicate cookies of the same name."""

    def test_falls_back_when_get_raises_conflict(self, client):
        from requests.cookies import CookieConflictError

        jar = MagicMock()
        jar.get.side_effect = CookieConflictError("multiple cookies")
        # NB: MagicMock(name=...) sets the mock's own name, not an attribute
        Cookie = namedtuple("Cookie", "name value")
        jar.__iter__ = lambda self: iter([
            Cookie("sesnonce", "old"),
            Cookie("other", "x"),
            Cookie("sesnonce", "new"),
        ])
        client.session.cookies = jar

        # Most recently set value wins; a raise here previously aborted the
        # nonce refresh and broke every later GWT call.
        assert client._cookie_value("sesnonce") == "new"

    def test_uses_get_when_unambiguous(self, client):
        jar = MagicMock()
        jar.get.return_value = "plain"
        client.session.cookies = jar
        assert client._cookie_value("sesnonce") == "plain"

    def test_returns_none_when_absent(self, client):
        jar = MagicMock()
        jar.get.return_value = None
        jar.__iter__ = lambda self: iter([])
        client.session.cookies = jar
        assert client._cookie_value("sesnonce") is None


class TestAuthentication:
    def test_get_anticsrf(self, client):
        mock_resp = MagicMock()
        mock_resp.text = '<input name="anticsrf" value="token123">'
        client.session.get = MagicMock(return_value=mock_resp)

        token = client._get_anticsrf()
        assert token == "token123"

    def test_get_anticsrf_missing(self, client):
        mock_resp = MagicMock()
        mock_resp.text = "<html>no token here</html>"
        client.session.get = MagicMock(return_value=mock_resp)

        with pytest.raises(RuntimeError, match="anti-CSRF"):
            client._get_anticsrf()

    def test_login_success_redirect(self, client):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"redirect": "https://cronometer.com/"}
        client.session.post = MagicMock(return_value=mock_resp)
        client.session.cookies = MagicMock()
        client.session.cookies.get = MagicMock(return_value="nonce123")

        client._login("csrf_token")
        assert client.nonce == "nonce123"

    def test_login_success_flag(self, client):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"success": True}
        client.session.post = MagicMock(return_value=mock_resp)
        client.session.cookies = MagicMock()
        client.session.cookies.get = MagicMock(return_value="nonce456")

        client._login("csrf_token")
        assert client.nonce == "nonce456"

    def test_login_error(self, client):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"error": "Invalid credentials"}
        client.session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(RuntimeError, match="Invalid credentials"):
            client._login("csrf_token")

    def test_login_no_nonce(self, client):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"redirect": "https://cronometer.com/"}
        client.session.post = MagicMock(return_value=mock_resp)
        client.session.cookies = MagicMock()
        client.session.cookies.get = MagicMock(return_value=None)

        with pytest.raises(RuntimeError, match="sesnonce"):
            client._login("csrf_token")

    def test_gwt_authenticate(self, client):
        mock_resp = MagicMock()
        mock_resp.text = "//OK[12345,1,['some','data'],0,7]"
        client.session.post = MagicMock(return_value=mock_resp)
        client.session.cookies = MagicMock()
        client.session.cookies.get = MagicMock(return_value="new_nonce")

        client._gwt_authenticate()
        assert client.user_id == "12345"
        assert client.nonce == "new_nonce"

    def test_gwt_authenticate_failure(self, client):
        mock_resp = MagicMock()
        mock_resp.text = "//EX[something went wrong]"
        client.session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(RuntimeError, match="GWT authenticate failed"):
            client._gwt_authenticate()

    def test_generate_auth_token(self, client):
        client.nonce = "test_nonce"
        client.user_id = "12345"

        mock_resp = MagicMock()
        mock_resp.text = '//OK["abc-token-123",0,7]'
        client.session.post = MagicMock(return_value=mock_resp)

        token = client._generate_auth_token()
        assert token == "abc-token-123"

    def test_generate_auth_token_rejects_gwt_exception(self, client):
        """A dead session returns HTTP 200 with a //EX payload.

        Without the //EX guard the first-quoted-string regex extracts
        "com.cronometer...NotLoggedInException/844385496" and returns it as a
        token, so _restore_session() caches a dead session and every later
        export 403s with the exception name in the nonce parameter.
        """
        client.nonce = "test_nonce"
        client.user_id = "12345"

        mock_resp = MagicMock()
        mock_resp.text = (
            '//EX[2,1,["com.cronometer.shared.user.exceptions.'
            'NotLoggedInException/844385496","Invalid or expired session"],0,7]'
        )
        client.session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(RuntimeError, match="Session rejected"):
            client._generate_auth_token()

    def test_restore_session_rejects_dead_session(self, client, tmp_path):
        """_restore_session must return False (and bin the pickle) on //EX."""
        import pickle

        client._cookie_path = tmp_path / ".session_cookies"
        client._cookie_path.write_bytes(pickle.dumps({
            "cookies": {"sesnonce": "stale"}, "nonce": "stale",
            "user_id": "12345", "gwt_permutation": "P", "gwt_header": "H",
        }))

        mock_resp = MagicMock()
        mock_resp.text = (
            '//EX[2,1,["com.cronometer.shared.user.exceptions.'
            'NotLoggedInException/844385496","Invalid or expired session"],0,7]'
        )
        with patch.object(client, "_discover_gwt_hashes"):
            client.session.post = MagicMock(return_value=mock_resp)
            assert client._restore_session() is False

        assert not client._cookie_path.exists()

    def test_restore_session_clears_stale_cookies(self, client, tmp_path):
        """Dead cookies must leave the session, not just the pickle.

        Cronometer serves /login/ without the anti-CSRF token to a request
        still carrying a stale session cookie, so leaving them attached breaks
        the fresh login that _restore_session's failure is supposed to trigger.
        """
        import pickle

        client._cookie_path = tmp_path / ".session_cookies"
        client._cookie_path.write_bytes(pickle.dumps({
            "cookies": {"sesnonce": "stale"}, "nonce": "stale",
            "user_id": "12345", "gwt_permutation": "P", "gwt_header": "H",
        }))

        mock_resp = MagicMock()
        mock_resp.text = (
            '//EX[2,1,["com.cronometer.shared.user.exceptions.'
            'NotLoggedInException/844385496","Invalid or expired session"],0,7]'
        )
        with patch.object(client, "_discover_gwt_hashes"):
            client.session.post = MagicMock(return_value=mock_resp)
            client._restore_session()

        assert len(client.session.cookies) == 0
        assert client.nonce is None
        assert client.user_id is None

    def test_authenticate_full_flow(self, client):
        with patch.object(client, "_restore_session", return_value=False) as m0, \
             patch.object(client, "_discover_gwt_hashes") as md, \
             patch.object(client, "_get_anticsrf", return_value="csrf") as m1, \
             patch.object(client, "_login") as m2, \
             patch.object(client, "_gwt_authenticate") as m3, \
             patch.object(client, "_save_session") as m4:
            client.authenticate()
            m0.assert_called_once()
            md.assert_called_once()
            m1.assert_called_once()
            m2.assert_called_once_with("csrf")
            m3.assert_called_once()
            m4.assert_called_once()
            assert client._authenticated

    def test_authenticate_restores_session(self, client):
        with patch.object(client, "_restore_session", return_value=True) as m0, \
             patch.object(client, "_get_anticsrf") as m1:
            client.authenticate()
            m0.assert_called_once()
            m1.assert_not_called()
            assert client._authenticated

    def test_authenticate_skips_if_already_done(self, client):
        client._authenticated = True
        with patch.object(client, "_get_anticsrf") as m:
            client.authenticate()
            m.assert_not_called()


class TestExports:
    def test_export_types_mapping(self):
        assert EXPORT_TYPES["servings"] == "servings"
        assert EXPORT_TYPES["daily_summary"] == "dailySummary"
        assert EXPORT_TYPES["exercises"] == "exercises"
        assert EXPORT_TYPES["biometrics"] == "biometrics"
        assert EXPORT_TYPES["notes"] == "notes"

    def test_export_parsed(self, client):
        csv_data = "Day,Food Name,Amount\n2026-01-01,Eggs,2.00 large\n"
        with patch.object(client, "export_raw", return_value=csv_data):
            rows = client.export_parsed("servings", date(2026, 1, 1))
            assert len(rows) == 1
            assert rows[0]["Food Name"] == "Eggs"
            assert rows[0]["Amount"] == "2.00 large"


# ---------------------------------------------------------------------------
# Helper to build synthetic GWT-RPC findFoods responses for unit tests.
# ---------------------------------------------------------------------------

def _build_find_foods_response(foods: list[dict]) -> str:
    """Build a minimal //OK[...] findFoods response from a list of food specs.

    Each food spec dict must have:
        name, measure_desc, food_id, food_source_id, score, keywords

    The string table is populated with class names first, then data strings
    deduplicated in insertion order.  Data tokens are assembled to match the
    field layout documented in the GWT-RPC spec.
    """
    # Canonical class names that always appear in the string table.
    class_names = [
        "java.util.ArrayList/4159755760",
        "com.cronometer.shared.foods.SearchHit/1606796888",
        "com.cronometer.shared.foods.FoodSource/4236433762",
        "com.cronometer.shared.foods.FoodType/3105214803",
    ]

    # Collect data strings in insertion order (locale always "en").
    data_strings: list[str] = []

    def _intern(s: str) -> int:
        """Return 1-based string table index, inserting if absent."""
        combined = class_names + data_strings
        if s in combined:
            return combined.index(s) + 1
        data_strings.append(s)
        return len(class_names) + len(data_strings)  # 1-based

    # Pre-compute string table refs for each food.
    food_refs = []
    for food in foods:
        locale_ref = _intern("en")
        measure_ref = _intern(food["measure_desc"])
        name_ref = _intern(food["name"])
        kw_ref = _intern(food["keywords"])
        food_refs.append(
            {
                "score": food["score"],
                "name_ref": name_ref,
                "food_id": food["food_id"],
                "measure_ref": measure_ref,
                "locale_ref": locale_ref,
                "food_source_id": food["food_source_id"],
                "popularity": food.get("popularity", 1000000),
                "kw_ref": kw_ref,
            }
        )

    string_table = class_names + data_strings
    searchhit_type_idx = 2  # always index 2 in class_names

    # Build data tokens.
    # Header: <string_table_size>, 0, <ArrayList type ref=1>
    data_tokens: list[int] = [len(string_table), 0, 1]
    # Number of SearchHit items.
    data_tokens.append(len(foods))

    for refs in food_refs:
        data_tokens += [
            refs["score"],
            0,                      # flags
            refs["name_ref"],
            refs["food_id"],
            refs["measure_ref"],
            refs["locale_ref"],
            refs["food_source_id"],
            refs["popularity"],
            refs["kw_ref"],
            searchhit_type_idx,     # SearchHit class ref
            3,                      # FoodSource class ref
            0,                      # FoodSource ordinal
            4,                      # FoodType class ref
            0,                      # FoodType ordinal
        ]

    import json as _json
    st_json = _json.dumps(string_table)
    tokens_str = ",".join(str(t) for t in data_tokens)
    return f"//OK[{tokens_str},{st_json},0,7]"


class TestParseFindFoods:
    """Unit tests for CronometerClient._parse_find_foods (no network calls)."""

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _parse(self, raw: str) -> list[dict]:
        return CronometerClient._parse_find_foods(raw)

    # ------------------------------------------------------------------
    # Happy path
    # ------------------------------------------------------------------

    def test_three_results_from_docstring_example(self):
        """Validate the concrete 3-result 'EGGS COOKED' example from the spec."""
        string_table = [
            "java.util.ArrayList/4159755760",
            "com.cronometer.shared.foods.SearchHit/1606796888",
            "com.cronometer.shared.foods.FoodSource/4236433762",
            "com.cronometer.shared.foods.FoodType/3105214803",
            "en",
            "1 large - 50g",
            "Egg, whole, cooked, hard-boiled",
            "egg whole cooked hard boiled",
            "1 large - 50g",
            "Egg, whole, cooked, scrambled",
            "egg whole cooked scrambled",
            "1 large (61g) - 91g",
            "Egg, whole, cooked, omelet",
            "egg whole cooked omelet",
        ]
        import json as _json
        st_json = _json.dumps(string_table)

        # Data tokens assembled manually per spec:
        # header: 14, 0, 7 (ArrayList type=7? — using 1 per helper convention,
        # but for this test we replicate the raw example numbers exactly)
        # SearchHit 1: score=100,flags=0,name_ref=7,food_id=1072102,
        #              measure_ref=6,locale_ref=5,src_id=464674,
        #              pop=1010000,kw_ref=8,type=2, then 3,0,4,0
        # SearchHit 2: score=100,...,type=2, then -3,0,-1,0
        # SearchHit 3: score=100,...,type=2, then -7,0,-5,0
        data_tokens = (
            "14,0,7,3,"
            "100,0,7,1072102,6,5,464674,1010000,8,2,3,0,4,0,"
            "100,0,10,1072101,9,5,464674,1009000,11,2,-3,0,-1,0,"
            "100,0,13,1072100,12,5,464674,1006000,14,2,-7,0,-5,0"
        )
        raw = f"//OK[{data_tokens},{st_json},0,7]"

        results = self._parse(raw)

        assert len(results) == 3

        assert results[0] == {
            "food_id": 1072102,
            "food_source_id": 464674,
            "name": "Egg, whole, cooked, hard-boiled",
            "measure_desc": "1 large - 50g",
            "score": 100,
        }
        assert results[1] == {
            "food_id": 1072101,
            "food_source_id": 464674,
            "name": "Egg, whole, cooked, scrambled",
            "measure_desc": "1 large - 50g",
            "score": 100,
        }
        assert results[2] == {
            "food_id": 1072100,
            "food_source_id": 464674,
            "name": "Egg, whole, cooked, omelet",
            "measure_desc": "1 large (61g) - 91g",
            "score": 100,
        }

    def test_single_result(self):
        raw = _build_find_foods_response(
            [
                {
                    "name": "Chicken Breast",
                    "measure_desc": "1 oz",
                    "food_id": 999,
                    "food_source_id": 111,
                    "score": 95,
                    "keywords": "chicken breast",
                }
            ]
        )
        results = self._parse(raw)
        assert len(results) == 1
        r = results[0]
        assert r["food_id"] == 999
        assert r["food_source_id"] == 111
        assert r["name"] == "Chicken Breast"
        assert r["measure_desc"] == "1 oz"
        assert r["score"] == 95

    def test_multiple_results_via_builder(self):
        foods = [
            {
                "name": "Salmon, Atlantic, farmed",
                "measure_desc": "3 oz",
                "food_id": 10001,
                "food_source_id": 4001,
                "score": 100,
                "keywords": "salmon atlantic farmed",
            },
            {
                "name": "Salmon, Pacific, coho",
                "measure_desc": "3 oz",
                "food_id": 10002,
                "food_source_id": 4001,
                "score": 90,
                "keywords": "salmon pacific coho",
            },
            {
                "name": "Salmon, canned",
                "measure_desc": "1 can - 418g",
                "food_id": 10003,
                "food_source_id": 4001,
                "score": 80,
                "keywords": "salmon canned",
            },
        ]
        raw = _build_find_foods_response(foods)
        results = self._parse(raw)

        assert len(results) == 3
        assert results[0]["name"] == "Salmon, Atlantic, farmed"
        assert results[1]["name"] == "Salmon, Pacific, coho"
        assert results[2]["name"] == "Salmon, canned"
        assert results[0]["score"] == 100
        assert results[1]["score"] == 90
        assert results[2]["score"] == 80

    def test_returned_dict_keys(self):
        raw = _build_find_foods_response(
            [
                {
                    "name": "Tuna",
                    "measure_desc": "1 can",
                    "food_id": 42,
                    "food_source_id": 7,
                    "score": 88,
                    "keywords": "tuna",
                }
            ]
        )
        result = self._parse(raw)[0]
        assert set(result.keys()) == {
            "food_id", "food_source_id", "name", "measure_desc", "score"
        }

    def test_measure_desc_preserved(self):
        raw = _build_find_foods_response(
            [
                {
                    "name": "Eggs",
                    "measure_desc": "1 large (61g)",
                    "food_id": 1,
                    "food_source_id": 2,
                    "score": 100,
                    "keywords": "eggs",
                }
            ]
        )
        assert self._parse(raw)[0]["measure_desc"] == "1 large (61g)"

    def test_food_id_and_source_are_integers(self):
        raw = _build_find_foods_response(
            [
                {
                    "name": "Spinach",
                    "measure_desc": "1 cup",
                    "food_id": 123456,
                    "food_source_id": 654321,
                    "score": 77,
                    "keywords": "spinach",
                }
            ]
        )
        result = self._parse(raw)[0]
        assert isinstance(result["food_id"], int)
        assert isinstance(result["food_source_id"], int)
        assert isinstance(result["score"], int)
        assert result["food_id"] == 123456
        assert result["food_source_id"] == 654321

    # ------------------------------------------------------------------
    # Zero results
    # ------------------------------------------------------------------

    def test_zero_results_returns_empty_list(self):
        raw = _build_find_foods_response([])
        results = self._parse(raw)
        assert results == []

    def test_zero_results_no_searchhit_in_string_table(self):
        """A string table with no SearchHit entry → empty list."""
        import json as _json
        st = ["java.util.ArrayList/4159755760", "some.other.Class/12345"]
        raw = f'//OK[2,0,1,{_json.dumps(st)},0,7]'
        assert self._parse(raw) == []

    # ------------------------------------------------------------------
    # Error handling
    # ------------------------------------------------------------------

    def test_raises_on_non_ok_prefix(self):
        with pytest.raises(ValueError, match="Unexpected GWT-RPC"):
            self._parse("//EX[some error]")

    def test_raises_on_missing_closing_suffix(self):
        with pytest.raises(ValueError, match="does not end with"):
            self._parse('//OK[1,["x"],0,6]')  # wrong closing number

    def test_raises_on_invalid_json_string_table(self):
        # Corrupt the string table JSON.
        raw = '//OK[1,[broken json,0,7]'
        with pytest.raises(Exception):
            self._parse(raw)

    # ------------------------------------------------------------------
    # Robustness / edge cases
    # ------------------------------------------------------------------

    def test_stray_type_ref_near_start_is_skipped(self):
        """A SearchHit type index appearing before 9 tokens are available
        must be silently skipped, not cause an IndexError."""
        import json as _json
        # Put the SearchHit type ref (2) as the very first data token.
        st = [
            "java.util.ArrayList/4159755760",
            "com.cronometer.shared.foods.SearchHit/1606796888",
        ]
        raw = f'//OK[2,{_json.dumps(st)},0,7]'
        # The token '2' at index 0 cannot look back 9 positions → skip it.
        assert self._parse(raw) == []

    def test_names_with_commas_and_special_chars(self):
        """Food names containing commas, hyphens, and parentheses survive
        the round-trip through the JSON string table correctly."""
        foods = [
            {
                "name": "Beef, ground, 80% lean / 20% fat (patty)",
                "measure_desc": "3 oz - 85g",
                "food_id": 55555,
                "food_source_id": 22222,
                "score": 100,
                "keywords": "beef ground 80 lean 20 fat patty",
            }
        ]
        raw = _build_find_foods_response(foods)
        result = self._parse(raw)[0]
        assert result["name"] == "Beef, ground, 80% lean / 20% fat (patty)"
        assert result["measure_desc"] == "3 oz - 85g"

    def test_deduplication_of_shared_measure_desc(self):
        """Two foods with the same measure_desc string share a single string
        table entry; both must still parse correctly."""
        foods = [
            {
                "name": "Apple",
                "measure_desc": "1 medium",
                "food_id": 1,
                "food_source_id": 10,
                "score": 100,
                "keywords": "apple",
            },
            {
                "name": "Pear",
                "measure_desc": "1 medium",
                "food_id": 2,
                "food_source_id": 10,
                "score": 90,
                "keywords": "pear",
            },
        ]
        raw = _build_find_foods_response(foods)
        results = self._parse(raw)
        assert len(results) == 2
        assert results[0]["measure_desc"] == "1 medium"
        assert results[1]["measure_desc"] == "1 medium"
        assert results[0]["name"] == "Apple"
        assert results[1]["name"] == "Pear"


class TestFindFoodsIntegration:
    """Tests for find_foods() — now backed by the REST food-search API.

    Cronometer removed the findFoods GWT-RPC method (its FoodSearchTabSelection
    parameter type is gone from the serialization policy), so these mock
    session.get rather than the GWT POST path.
    """

    @staticmethod
    def _hit(name, food_source_id, food_id, measure="1 cup", score=95, source="NCCDB"):
        """One REST search hit. Note measureId carries the client's food_id."""
        return {
            "name": name,
            "id": food_source_id,
            "measureId": food_id,
            "measureDisplayName": measure,
            "score": score,
            "source": source,
            "type": "FOOD",
        }

    def _mock_get(self, client, payload):
        get_mock = MagicMock(
            return_value=MagicMock(
                json=lambda: payload, raise_for_status=lambda: None
            )
        )
        client._authenticated = True
        client.user_id = "42"
        client.session.get = get_mock
        return get_mock

    def test_find_foods_returns_list(self, client):
        self._mock_get(client, [self._hit("Broccoli", 100, 300)])

        results = client.find_foods("broccoli")

        assert isinstance(results, list)
        assert len(results) == 1
        assert results[0]["name"] == "Broccoli"
        assert results[0]["food_id"] == 300
        assert results[0]["food_source_id"] == 100
        assert results[0]["measure_desc"] == "1 cup"

    def test_find_foods_zero_results(self, client):
        self._mock_get(client, [])
        assert client.find_foods("xyzzy_no_match") == []

    def test_find_foods_uppercases_query(self, client):
        get_mock = self._mock_get(client, [])

        client.find_foods("chicken breast")

        params = get_mock.call_args[1]["params"]
        assert params["query"] == "CHICKEN BREAST"

    def test_find_foods_hits_user_scoped_url(self, client):
        get_mock = self._mock_get(client, [])

        client.find_foods("eggs")

        url = get_mock.call_args[0][0]
        assert url == "https://cronometer.com/api/v3/user/42/food-search/string"

    def test_find_foods_passes_max_results(self, client):
        get_mock = self._mock_get(client, [])

        client.find_foods("eggs", max_results=250)

        assert get_mock.call_args[1]["params"]["maxResults"] == 250

    def test_measure_id_field_maps_to_food_id(self, client):
        """Regression guard: REST 'measureId' is food_id, NOT a measure id.

        Real values from Safe Catch tuna. Mapping these the obvious-looking way
        round produces diary entries that cannot be resolved.
        """
        self._mock_get(
            client, [self._hit("Safe Catch, Wild Elite Pure Tuna", 24272784, 66395420)]
        )

        food = client.find_foods("safe catch")[0]

        assert food["food_source_id"] == 24272784
        assert food["food_id"] == 66395420


class TestGetFood:
    """Tests for get_food() — now backed by the REST food API.

    Cronometer removed the getFood GWT-RPC method (2026-12-05: it no longer
    appears in the CronometerService method table, and calling it returns
    IncompatibleRemoteServiceException). The web app now fetches
    GET /api/v3/food/{food_source_id}.
    """

    @staticmethod
    def _measure(measure_id, name, grams, derived=False):
        """One REST measure, trimmed from a live response (eggs, 464674)."""
        return {
            "id": measure_id,
            "name": name,
            "value": grams,
            "amount": 1.0,
            "type": "Weight",
            "derived": derived,
            "derivable": False,
            "hidden": False,
            "translations": [],
        }

    def _mock_get(self, client, payload, status=200):
        resp = MagicMock(status_code=status, json=lambda: payload)
        resp.raise_for_status = MagicMock()
        get_mock = MagicMock(return_value=resp)
        client._authenticated = True
        client.user_id = "42"
        client.session.get = get_mock
        client.session.post = MagicMock(
            side_effect=AssertionError("get_food must not use GWT-RPC")
        )
        return get_mock

    def test_hits_rest_food_url(self, client):
        get_mock = self._mock_get(client, {"id": 464674, "measures": []})

        client.get_food(464674)

        assert get_mock.call_args[0][0] == "https://cronometer.com/api/v3/food/464674"

    def test_maps_measures(self, client):
        self._mock_get(client, {"id": 464674, "measures": [
            self._measure(1072101, "large", 50.0),
            self._measure(1072106, "tsp, chopped", 2.8333570200000002),
        ]})

        result = client.get_food(464674)

        assert result["food_source_id"] == 464674
        assert result["measures"] == [
            {"measure_id": 1072101, "description": "large", "weight_grams": 50.0},
            {"measure_id": 1072106, "description": "tsp, chopped", "weight_grams": 2.83},
        ]

    def test_derived_measure_excluded(self, client):
        self._mock_get(client, {"id": 500, "measures": [
            self._measure(200, "tbsp", 14.0),
            self._measure(999999, "mL", 1.0, derived=True),
        ]})

        ids = [m["measure_id"] for m in client.get_food(500)["measures"]]

        assert ids == [200]

    def test_reauthenticates_once_on_401(self, client):
        ok = MagicMock(status_code=200, json=lambda: {"id": 1, "measures": []})
        denied = MagicMock(status_code=401)
        client._authenticated = True
        client.session.get = MagicMock(side_effect=[denied, ok])
        with patch.object(client, "_reauthenticate") as reauth:
            assert client.get_food(1)["measures"] == []
        reauth.assert_called_once()

    def test_http_error_raises(self, client):
        get_mock = self._mock_get(client, {}, status=404)
        get_mock.return_value.raise_for_status.side_effect = requests.HTTPError("404")

        with pytest.raises(requests.HTTPError):
            client.get_food(1)

    @staticmethod
    def _html_page():
        """A 200 that is not JSON, e.g. a login page after a redirect."""
        def not_json():
            raise requests.JSONDecodeError("Expecting value", "<html>", 0)
        return MagicMock(status_code=200, json=not_json, url="https://cronometer.com/login/")

    def test_reauthenticates_once_on_non_json_page(self, client):
        ok = MagicMock(status_code=200, json=lambda: {"id": 1, "measures": []})
        client._authenticated = True
        client.session.get = MagicMock(side_effect=[self._html_page(), ok])
        with patch.object(client, "_reauthenticate") as reauth:
            assert client.get_food(1)["measures"] == []
        reauth.assert_called_once()

    def test_non_json_after_relogin_raises_clear_error(self, client):
        client._authenticated = True
        client.session.get = MagicMock(side_effect=[self._html_page(), self._html_page()])
        with patch.object(client, "_reauthenticate"):
            with pytest.raises(RuntimeError, match="not JSON"):
                client.get_food(1)

    @pytest.mark.parametrize("payload", [
        {"id": 1, "measures": None},
        {"id": 1, "measures": [{"id": 5, "name": "large", "value": None}]},
        {"id": 1, "measures": [{"name": "large", "value": 50.0}]},
        {"id": 1, "measures": [{"id": 5, "name": "large"}]},
        {"id": 1},
        {"id": 1, "measures": [None]},
        {"id": 1, "measures": ["large"]},
        {"id": 1, "measures": [{"id": True, "name": "large", "value": 50.0}]},
        {"id": 1, "measures": [{"id": 5, "name": "large", "value": False}]},
    ])
    def test_malformed_measures_raise_clear_error(self, client, payload):
        self._mock_get(client, payload)
        with pytest.raises(ValueError, match="measure"):
            client.get_food(1)

    def test_null_name_becomes_empty_string(self, client):
        self._mock_get(client, {"id": 1, "measures": [
            {"id": 5, "name": None, "value": 50.0}]})
        assert client.get_food(1)["measures"][0]["description"] == ""


class TestFindFoodsReauth:
    def test_reauthenticates_once_on_non_json_page(self, client):
        ok = MagicMock(status_code=200, json=lambda: [])
        client._authenticated = True
        client.user_id = "42"
        client.session.get = MagicMock(side_effect=[TestGetFood._html_page(), ok])
        with patch.object(client, "_reauthenticate") as reauth:
            assert client.find_foods("egg") == []
        reauth.assert_called_once()

    def test_logs_in_before_building_url(self, client):
        """user_id is only known after login; the URL must not say user/None."""
        client._authenticated = False
        client.user_id = None
        client.session.get = MagicMock(return_value=MagicMock(status_code=200, json=lambda: []))

        def login():
            client._authenticated = True
            client.user_id = "42"
        with patch.object(client, "authenticate", side_effect=login):
            client.find_foods("egg")
        assert "/user/42/" in client.session.get.call_args[0][0]


class TestAddServing:
    """Tests for add_serving — universal measure fallback and response parsing."""

    def _make_client(self):
        c = CronometerClient(username="test@x.com", password="pw")
        c._authenticated = True
        c.nonce = "n"
        c.user_id = "42"
        return c

    def _mock_update_response(self, serving_id="D9TEST", food_id=502518, fsid=55985):
        # Live layout since issue #13: one leading field fewer than before.
        return (
            f'//OK[0,{food_id},"{serving_id}",{fsid},170.0,2107848,0,'
            f'124399,0,1,1,2026,3,5,4,3,2,1,1,'
            f'["java.util.ArrayList/4159755760"],0,7]'
        )

    def test_universal_measure_fallback(self):
        """measure_id=0 should auto-select UNIVERSAL_MEASURE_ID."""
        c = self._make_client()
        resp_text = self._mock_update_response()
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp_text, raise_for_status=lambda: None)
        )

        result = c.add_serving(
            food_id=502518, food_source_id=55985,
            measure_id=0, quantity=170, weight_grams=170,
            day=date(2026, 3, 5),
        )

        # Verify the GWT body uses UNIVERSAL_MEASURE_ID
        call_body = c.session.post.call_args[1].get("data") or c.session.post.call_args[0][1]
        assert str(UNIVERSAL_MEASURE_ID) in call_body
        assert result["serving_id"] == "D9TEST"

    def test_explicit_measure_id_not_overridden(self):
        """Non-zero measure_id should be used as-is."""
        c = self._make_client()
        resp_text = self._mock_update_response()
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp_text, raise_for_status=lambda: None)
        )

        c.add_serving(
            food_id=502518, food_source_id=55985,
            measure_id=65541, quantity=4, weight_grams=200,
            day=date(2026, 3, 5),
        )

        call_body = c.session.post.call_args[1].get("data") or c.session.post.call_args[0][1]
        assert "|65541|" in call_body

    def test_response_parsing(self):
        c = self._make_client()
        resp_text = self._mock_update_response(
            serving_id="D9FRtZ", food_id=176206122, fsid=53718799
        )
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp_text, raise_for_status=lambda: None)
        )

        result = c.add_serving(
            food_id=176206122, food_source_id=53718799,
            measure_id=0, quantity=14, weight_grams=14,
            day=date(2026, 3, 5),
        )
        assert result["serving_id"] == "D9FRtZ"
        assert result["food_id"] == 176206122
        assert result["food_source_id"] == 53718799

    def test_diary_group_in_body(self):
        """diary_group should appear in the GWT body."""
        c = self._make_client()
        resp_text = self._mock_update_response()
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp_text, raise_for_status=lambda: None)
        )

        c.add_serving(
            food_id=502518, food_source_id=55985,
            measure_id=0, quantity=170, weight_grams=170,
            day=date(2026, 3, 5), diary_group=2,
        )

        call_body = c.session.post.call_args[1].get("data") or c.session.post.call_args[0][1]
        # quantity|diary_group|0|measure_id pattern
        assert "|2|0|" in call_body

    def test_integer_quantity_no_decimal(self):
        """Integer quantities should be sent without decimal point."""
        c = self._make_client()
        resp_text = self._mock_update_response()
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp_text, raise_for_status=lambda: None)
        )

        c.add_serving(
            food_id=502518, food_source_id=55985,
            measure_id=0, quantity=170.0, weight_grams=170.0,
            day=date(2026, 3, 5),
        )

        call_body = c.session.post.call_args[1].get("data") or c.session.post.call_args[0][1]
        # Should contain "170|" not "170.0|"
        assert "170|" in call_body

    def test_serving_matches_live_serialization_policy(self):
        """Serving uses the current type signature and field layout (issue #13).

        Cronometer's Oct 2026 deploy changed Serving to signature 2895043750
        and dropped its last serialized field: after the Day it writes
        bool, bool, obj, int, obj, int, double, int, long, int, int.
        """
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text=self._mock_update_response(), raise_for_status=lambda: None
            )
        )

        c.add_serving(
            food_id=1072101, food_source_id=464674,
            measure_id=5, quantity=1, weight_grams=50,
            day=date(2026, 3, 4), diary_group=1,
        )

        call_body = c.session.post.call_args[1].get("data") or c.session.post.call_args[0][1]
        assert "com.cronometer.shared.entries.models.Serving/2895043750|" in call_body
        assert call_body.endswith(
            "|11|12|4|3|2026|1|1|0|65541|0|0|50|464674|A|1072101|0|"
        )


class TestRemoveServing:
    def test_remove_success(self):
        c = CronometerClient(username="test@x.com", password="pw")
        c._authenticated = True
        c.nonce = "n"
        c.user_id = "42"
        c.session.post = MagicMock(
            return_value=MagicMock(
                text="//OK[[],0,7]", raise_for_status=lambda: None
            )
        )

        result = c.remove_serving("D9TEST")
        assert result is True

        call_body = c.session.post.call_args[1].get("data") or c.session.post.call_args[0][1]
        assert "D9TEST" in call_body

    def test_remove_failure(self):
        c = CronometerClient(username="test@x.com", password="pw")
        c._authenticated = True
        c.nonce = "n"
        c.user_id = "42"
        c.session.post = MagicMock(
            return_value=MagicMock(
                text="//EX[error removing]", raise_for_status=lambda: None
            )
        )

        with pytest.raises(RuntimeError):
            c.remove_serving("D9BAD")


class TestSessionPersistence:
    def test_save_and_restore(self, client, tmp_path):
        """Session save/restore round-trip."""
        cookie_path = tmp_path / ".session_cookies"
        client._cookie_path = cookie_path
        client.nonce = "saved_nonce"
        client.user_id = "12345"
        client.gwt_permutation = "PERM123"
        client.gwt_header = "HDR456"
        client.session.cookies.set("sesnonce", "saved_nonce")

        client._save_session()
        assert cookie_path.exists()

        # Create a new client and restore
        c2 = CronometerClient(username="test@x.com", password="pw")
        c2._cookie_path = cookie_path

        with patch.object(c2, "_discover_gwt_hashes"), \
             patch.object(c2, "_generate_auth_token", return_value="token"):
            restored = c2._restore_session()

        assert restored is True
        assert c2.nonce == "saved_nonce"
        assert c2.user_id == "12345"
        assert c2.gwt_permutation == "PERM123"
        assert c2.gwt_header == "HDR456"

    def test_restore_missing_file(self, client, tmp_path):
        client._cookie_path = tmp_path / "nonexistent"
        assert client._restore_session() is False

    def test_restore_invalid_session_deletes_file(self, client, tmp_path):
        """If session validation fails, the cookie file should be deleted."""
        cookie_path = tmp_path / ".session_cookies"
        client._cookie_path = cookie_path
        client.nonce = "old"
        client.user_id = "1"
        client.session.cookies.set("sesnonce", "old")
        client._save_session()

        c2 = CronometerClient(username="test@x.com", password="pw")
        c2._cookie_path = cookie_path

        with patch.object(c2, "_discover_gwt_hashes"), \
             patch.object(c2, "_generate_auth_token", side_effect=RuntimeError("expired")):
            restored = c2._restore_session()

        assert restored is False
        assert not cookie_path.exists()


NOT_LOGGED_IN = (
    '//EX[2,1,["com.cronometer.shared.user.exceptions.NotLoggedInException/844385496",'
    '"Invalid or expired session"],0,7]'
)


class TestSessionExpiryRecovery:
    """A session that dies mid-process is replaced by one fresh login."""

    def _make_client(self, tmp_path):
        c = CronometerClient(username="test@x.com", password="pw")
        c._cookie_path = tmp_path / ".session_cookies"
        c._authenticated = True
        c.nonce = "old-nonce"
        c.user_id = "12345"
        c.gwt_header = "HDR456"
        return c

    def _fake_login(self, c):
        """Stand in for the network login; only a real re-login mints a new nonce."""
        def authenticate():
            if not c._authenticated:
                c.nonce = "new-nonce"
                c._authenticated = True
        return patch.object(c, "authenticate", side_effect=authenticate)

    def _resp(self, text="", status=200, json=None):
        resp = MagicMock(text=text, status_code=status)
        resp.json.return_value = json
        if status >= 400:
            resp.raise_for_status.side_effect = requests.HTTPError(f"{status} Error")
        return resp

    def test_gwt_call_retries_with_fresh_nonce(self, tmp_path):
        c = self._make_client(tmp_path)
        c.session.post = MagicMock(
            side_effect=[self._resp(NOT_LOGGED_IN), self._resp("//OK[[],0,7]")]
        )
        with self._fake_login(c):
            assert c.remove_serving("D80lp$") is True
        retry_body = c.session.post.call_args_list[1][1]["data"]
        assert "new-nonce" in retry_body
        assert "old-nonce" not in retry_body

    def test_nonce_swap_leaves_user_text_alone(self, tmp_path):
        """Only the pipe-delimited nonce field is swapped, not lookalike text."""
        c = self._make_client(tmp_path)
        c.session.post = MagicMock(
            side_effect=[self._resp(NOT_LOGGED_IN), self._resp("//OK[[],0,7]")]
        )
        with self._fake_login(c):
            c._gwt_post("7|0|4|HDR456|old-nonce|Plan old-nonce trial|1|2|")
        retry_body = c.session.post.call_args_list[1][1]["data"]
        assert retry_body == "7|0|4|HDR456|new-nonce|Plan old-nonce trial|1|2|"

    def test_diary_group_fetch_recovers(self, tmp_path):
        """A dead session must not degrade custom groups to the defaults."""
        from tests.test_diary_groups import RENAMED_ACCOUNT, build_settings_response

        c = self._make_client(tmp_path)
        c.session.post = MagicMock(side_effect=[
            self._resp(NOT_LOGGED_IN),
            self._resp(build_settings_response(RENAMED_ACCOUNT)),
        ])
        with self._fake_login(c):
            groups = c.diary_groups
        assert [g["name"] for g in groups][:2] == ["Data", "Morning Fluids"]

    def test_gwt_call_retries_only_once(self, tmp_path):
        c = self._make_client(tmp_path)
        c.session.post = MagicMock(return_value=self._resp(NOT_LOGGED_IN))
        with self._fake_login(c):
            with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
                c.remove_serving("D80lp$")
        assert c.session.post.call_count == 2

    def test_gwt_other_errors_do_not_relogin(self, tmp_path):
        c = self._make_client(tmp_path)
        c.session.post = MagicMock(return_value=self._resp("//EX[not found]"))
        with self._fake_login(c) as login:
            with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
                c.remove_serving("D80lp$")
        assert c.session.post.call_count == 1
        assert c.nonce == "old-nonce"
        login.assert_called_once()  # the caller's own authenticate(), no re-login

    @pytest.mark.parametrize("content_type", ["text/csv", "text/csv; charset=ISO-8859-1"])
    def test_export_decodes_utf8_csv(self, tmp_path, content_type):
        # Cronometer sends UTF-8 bytes; requests falls back to ISO-8859-1 for text/*
        # without a charset, which turned "café" into "cafÃ©".
        c = self._make_client(tmp_path)
        c.session.post = MagicMock(return_value=self._resp('//OK[1,["tok123"],0,7]'))
        resp = requests.Response()
        resp.status_code = 200
        resp.headers["Content-Type"] = content_type
        resp._content = "Food Name,Amount\nMCP check | café,1\n".encode("utf-8")
        resp.encoding = requests.utils.get_encoding_from_headers(resp.headers)  # as the adapter does
        c.session.get = MagicMock(return_value=resp)
        with self._fake_login(c):
            assert c.export_raw("servings") == "Food Name,Amount\nMCP check | café,1\n"

    def test_export_recovers_from_rejected_token(self, tmp_path):
        c = self._make_client(tmp_path)
        c.session.post = MagicMock(
            side_effect=[self._resp(NOT_LOGGED_IN), self._resp('//OK[1,["tok123"],0,7]')]
        )
        c.session.get = MagicMock(return_value=self._resp("Date,Energy\n"))
        with self._fake_login(c):
            assert c.export_raw("daily_summary") == "Date,Energy\n"
        assert "new-nonce" in c.session.post.call_args_list[1][1]["data"]
        assert c.session.get.call_args[1]["params"]["nonce"] == "tok123"

    def test_food_search_recovers_from_401(self, tmp_path):
        c = self._make_client(tmp_path)
        hit = {"id": 451621, "measureId": 1003369, "name": "Raspberry, Fresh"}
        c.session.get = MagicMock(
            side_effect=[self._resp(status=401), self._resp(json=[hit])]
        )
        with self._fake_login(c):
            results = c.find_foods("raspberry")
        assert results[0]["food_source_id"] == 451621
        assert c.session.get.call_count == 2

    def test_food_search_retries_only_once(self, tmp_path):
        c = self._make_client(tmp_path)
        c.session.get = MagicMock(return_value=self._resp(status=401))
        with self._fake_login(c):
            with pytest.raises(requests.HTTPError):
                c.find_foods("raspberry")
        assert c.session.get.call_count == 2

    def test_relogin_discards_stale_state(self, tmp_path):
        c = self._make_client(tmp_path)
        c.session.cookies.set("sesnonce", "old-nonce")
        c._cookie_path.write_bytes(b"stale")
        c._diary_groups = [{"wire_index": 1}]
        with patch.object(c, "authenticate") as login:
            c._reauthenticate()
        login.assert_called_once()
        assert c._authenticated is False
        assert len(c.session.cookies) == 0
        assert c._diary_groups is None
        assert not c._cookie_path.exists()


# ── Macro Target Tests ──────────────────────────────────────────────────


_DAILY_TEMPLATE_TYPES = (
    '["com.cronometer.shared.targets.models.MacroTargetTemplate/3691130822",'
    '"java.lang.Boolean/476441737",'
    '"java.lang.Double/858496421",'
    '"com.cronometer.shared.entries.models.Day/782579793",'
    '"java.lang.Integer/3438268394",'
)


class TestParseMacroTargetTemplate:
    """Tests for _parse_macro_target_template static parser.

    Fixtures follow the live wire layout; values in templates not already
    public in this repo are altered.
    """

    SAMPLE_RESPONSE = (
        '//OK[0,155.0,3,6,0,0,124947,5,1,0,85.0,3,1970.0,3,2026,3,7,4,0,12.0,3,0,2,1,'
        + _DAILY_TEMPLATE_TYPES + '"Keto Rigorous"],0,7]'
    )

    # A template with no calorie target: the slot is a bare null (0).
    NULL_CALORIES = (
        '//OK[0,150.0,3,6,0,0,109110,5,1,0,70.0,3,0,2025,11,29,4,0,40.0,3,0,2,1,'
        + _DAILY_TEMPLATE_TYPES + '"Fast Day"],0,7]'
    )

    def test_parses_macro_values(self):
        result = CronometerClient._parse_macro_target_template(self.SAMPLE_RESPONSE)
        assert result["protein_g"] == 155.0
        assert result["fat_g"] == 85.0
        assert result["calories"] == 1970.0
        assert result["carbs_g"] == 12.0

    def test_parses_template_name(self):
        result = CronometerClient._parse_macro_target_template(self.SAMPLE_RESPONSE)
        assert result["template_name"] == "Keto Rigorous"

    def test_unset_macro_is_none_not_zero(self):
        """Issue #5: one unset macro used to zero out all four."""
        result = CronometerClient._parse_macro_target_template(self.NULL_CALORIES)
        assert result == {
            "protein_g": 150.0,
            "fat_g": 70.0,
            "calories": None,
            "carbs_g": 40.0,
            "template_name": "Fast Day",
        }

    def test_rejects_error_response(self):
        with pytest.raises(ValueError, match="Could not parse"):
            CronometerClient._parse_macro_target_template("//EX[error]")

    def test_rejects_unexpected_shape(self):
        with pytest.raises(ValueError, match="Could not parse"):
            CronometerClient._parse_macro_target_template("//OK[[],0,7]")


class TestParseAllMacroSchedules:
    """Tests for _parse_all_macro_schedules static parser."""

    # Captured from live Cronometer (all 7 days = "Retatrutide GI-Optimized").
    # One MacroSchedule per line; GWT reads the stream from the end.
    SAMPLE_RESPONSE = (
        '//OK[0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,-6,5,6,4,3,2,'
        '0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,-6,5,5,4,3,2,'
        '0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,-6,5,4,4,3,2,'
        '0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,-6,5,3,4,3,2,'
        '0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,-6,5,2,4,3,2,'
        '0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,-6,5,1,4,3,2,'
        '0,190.0,7,9,0,0,141154,8,0,0,80.0,7,1800.0,7,0,0,80.0,7,0,6,5,0,4,3,2,'
        '7,1,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.targets.models.MacroSchedule/1128420842",'
        '"com.cronometer.shared.targets.DayOfWeek/913617675",'
        '"com.cronometer.shared.targets.DayOfWeek$DayOfWeekEnum/3974900421",'
        '"com.cronometer.shared.targets.models.MacroTargetTemplate/3691130822",'
        '"java.lang.Boolean/476441737",'
        '"java.lang.Double/858496421",'
        '"java.lang.Integer/3438268394",'
        '"Retatrutide GI-Optimized"],0,7]'
    )

    def test_returns_7_entries(self):
        schedules = CronometerClient._parse_all_macro_schedules(self.SAMPLE_RESPONSE)
        assert len(schedules) == 7

    def test_all_days_present(self):
        schedules = CronometerClient._parse_all_macro_schedules(self.SAMPLE_RESPONSE)
        days = [s["day_of_week"] for s in schedules]
        assert sorted(days) == [0, 1, 2, 3, 4, 5, 6]

    def test_day_names(self):
        schedules = CronometerClient._parse_all_macro_schedules(self.SAMPLE_RESPONSE)
        names = [s["day_name"] for s in schedules]
        assert names == [
            "Sunday", "Monday", "Tuesday", "Wednesday",
            "Thursday", "Friday", "Saturday",
        ]

    def test_macro_values(self):
        schedules = CronometerClient._parse_all_macro_schedules(self.SAMPLE_RESPONSE)
        for s in schedules:
            assert s["protein_g"] == 190.0
            assert s["fat_g"] == 80.0
            assert s["calories"] == 1800.0
            assert s["carbs_g"] == 80.0

    def test_template_name(self):
        schedules = CronometerClient._parse_all_macro_schedules(self.SAMPLE_RESPONSE)
        for s in schedules:
            assert s["template_name"] == "Retatrutide GI-Optimized"

    def test_template_id(self):
        schedules = CronometerClient._parse_all_macro_schedules(self.SAMPLE_RESPONSE)
        for s in schedules:
            assert s["template_id"] == 141154

    def test_rejects_error_response(self):
        with pytest.raises(ValueError, match="Could not parse"):
            CronometerClient._parse_all_macro_schedules("//EX[error]")

    def test_rejects_unexpected_shape(self):
        raw = '//OK[1,2,3,["java.util.ArrayList/4159755760"],0,7]'
        with pytest.raises(ValueError, match="Could not parse"):
            CronometerClient._parse_all_macro_schedules(raw)


class TestGetDailyMacroTargets:
    """Tests for get_daily_macro_targets (mocked GWT calls)."""

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c._authenticated = True
        c.nonce = "testnonce"
        c.user_id = "42"
        c.gwt_header = "AAAA"
        c.session = MagicMock()
        return c

    def test_calls_gwt_post_with_date(self):
        c = self._make_client()
        resp = (
            '//OK[0,180.0,3,6,0,0,99999,5,1,0,100.0,3,2200.0,3,2026,3,8,4,0,50.0,3,0,2,1,'
            + _DAILY_TEMPLATE_TYPES + '"Custom"],0,7]'
        )
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp, raise_for_status=lambda: None)
        )
        result = c.get_daily_macro_targets(day=date(2026, 3, 8))

        assert result["protein_g"] == 180.0
        assert result["fat_g"] == 100.0
        assert result["calories"] == 2200.0
        assert result["carbs_g"] == 50.0
        assert result["template_name"] == "Custom"

        # Verify the date appeared in the request body
        call_body = c.session.post.call_args[1].get("data", "")
        assert "|8|3|2026|" in call_body

    def test_defaults_to_today(self):
        c = self._make_client()
        resp = TestParseMacroTargetTemplate.SAMPLE_RESPONSE
        c.session.post = MagicMock(
            return_value=MagicMock(text=resp, raise_for_status=lambda: None)
        )
        result = c.get_daily_macro_targets()
        assert result["protein_g"] == 155.0


class TestUpdateDailyTargets:
    """Tests for update_daily_targets (mocked GWT calls)."""

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c._authenticated = True
        c.nonce = "testnonce"
        c.user_id = "42"
        c.gwt_header = "AAAA"
        c.session = MagicMock()
        return c

    def test_success_returns_true(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[1,2,1,["ResponseEvent","Success"],0,7]',
                raise_for_status=lambda: None,
            )
        )
        result = c.update_daily_targets(
            day=date(2026, 3, 8),
            protein_g=180, fat_g=100, carbs_g=50, calories=2200,
        )
        assert result is True

    def test_failure_raises(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//EX[some error]',
                raise_for_status=lambda: None,
            )
        )
        with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
            c.update_daily_targets(
                day=date(2026, 3, 8),
                protein_g=180, fat_g=100, carbs_g=50, calories=2200,
            )

    def test_body_contains_values(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[1,2,1,["ResponseEvent","Success"],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.update_daily_targets(
            day=date(2026, 3, 8),
            protein_g=180, fat_g=100, carbs_g=50, calories=2200,
            template_name="My Custom",
        )
        call_body = c.session.post.call_args[1].get("data", "")
        assert "|180|" in call_body or "180" in call_body
        assert "|100|" in call_body or "100" in call_body
        assert "|50|" in call_body or "50" in call_body
        assert "|2200|" in call_body or "2200" in call_body
        assert "My Custom" in call_body


# ── Macro Target Templates Parser Tests ──────────────────────────────

class TestParseMacroTargetTemplates:
    """Tests for _parse_macro_target_templates static parser."""

    # Live wire layout, one template per line (GWT reads from the end, so the
    # last line is the first template). Values in templates not already public
    # in this repo are altered. Fast Day and Feast Day have no calorie target;
    # Ratio Plan has only carbs and protein.
    SAMPLE_RESPONSE = (
        '//OK[0,190.0,4,11,0,0,141154,5,0,0,80.0,4,1800.0,4,0,0,80.0,4,-3,2,'
        '0,155.0,4,10,0,0,124947,5,1,0,85.0,4,1970.0,4,0,0,12.0,4,-3,2,'
        '0,150.0,4,9,0,0,109110,5,1,0,70.0,4,0,0,0,40.0,4,-3,2,'
        '0,160.0,4,8,0,0,109109,5,1,0,120.0,4,0,0,0,220.0,4,-3,2,'
        '0,1.0,4,7,5,6,47492,5,0,0,0,0,0,0,25.0,4,0,3,2,'
        '5,1,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.targets.models.MacroTargetTemplate/3691130822",'
        '"java.lang.Boolean/476441737",'
        '"java.lang.Double/858496421",'
        '"java.lang.Integer/3438268394",'
        '"Rigorous",'
        '"Ratio Plan",'
        '"Feast Day",'
        '"Fast Day",'
        '"Keto Rigorous",'
        '"Retatrutide GI-Optimized"],0,7]'
    )

    def test_parses_every_template(self):
        """Templates with unset macros used to be dropped or shifted."""
        result = CronometerClient._parse_macro_target_templates(self.SAMPLE_RESPONSE)
        assert [t["template_name"] for t in result] == [
            "Ratio Plan", "Feast Day", "Fast Day",
            "Keto Rigorous", "Retatrutide GI-Optimized",
        ]

    def test_template_macro_values(self):
        result = CronometerClient._parse_macro_target_templates(self.SAMPLE_RESPONSE)
        assert result[3] == {
            "template_id": 124947,
            "template_name": "Keto Rigorous",
            "protein_g": 155.0,
            "fat_g": 85.0,
            "calories": 1970.0,
            "carbs_g": 12.0,
        }

    def test_unset_macros_are_none_and_do_not_shift(self):
        result = CronometerClient._parse_macro_target_templates(self.SAMPLE_RESPONSE)
        assert result[1] == {
            "template_id": 109109,
            "template_name": "Feast Day",
            "protein_g": 160.0,
            "fat_g": 120.0,
            "calories": None,
            "carbs_g": 220.0,
        }
        assert result[0]["fat_g"] is None
        assert result[0]["calories"] is None

    def test_rejects_error_response(self):
        with pytest.raises(ValueError, match="Could not parse"):
            CronometerClient._parse_macro_target_templates("//EX[err]")

    def test_rejects_unexpected_shape(self):
        raw = '//OK[1,2,["java.util.ArrayList/4159755760"],0,7]'
        with pytest.raises(ValueError, match="Could not parse"):
            CronometerClient._parse_macro_target_templates(raw)


# ── Fasting Parser Tests ─────────────────────────────────────────────

class TestParseFastingStats:
    """Tests for _parse_fasting_stats static parser."""

    SAMPLE_RESPONSE = (
        '//OK[120.5,36.0,18.5,15,1,'
        '["com.cronometer.shared.fasting.FastingStats/1234567890"],0,7]'
    )

    def test_parses_stats(self):
        result = CronometerClient._parse_fasting_stats(self.SAMPLE_RESPONSE)
        assert result["total_hours"] == 120.5
        assert result["longest_fast_hours"] == 36.0
        assert result["seven_fast_avg_hours"] == 18.5
        assert result["completed_count"] == 15

    def test_returns_empty_dict_for_invalid(self):
        assert CronometerClient._parse_fasting_stats("//EX[err]") == {}

    def test_returns_defaults_for_empty(self):
        raw = '//OK[0,1,["com.cronometer.shared.fasting.FastingStats/1234567890"],0,7]'
        result = CronometerClient._parse_fasting_stats(raw)
        assert result["total_hours"] == 0.0


class TestParseFasts:
    """Tests for _parse_fasts static parser."""

    SAMPLE_RESPONSE = (
        '//OK["Ab1Cd","Ef2Gh",54321,12345,0,0,2,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.fasting.Fast/2345678901",'
        '"16:8 Fast"],0,7]'
    )

    EMPTY_RESPONSE = (
        '//OK[0,1,["java.util.ArrayList/4159755760"],0,7]'
    )

    def test_returns_empty_for_invalid(self):
        assert CronometerClient._parse_fasts("//EX[err]") == []

    def test_returns_empty_for_no_fasts(self):
        assert CronometerClient._parse_fasts(self.EMPTY_RESPONSE) == []

    def test_parses_fast_with_timestamps(self):
        result = CronometerClient._parse_fasts(self.SAMPLE_RESPONSE)
        assert len(result) >= 1
        fast = result[0]
        assert "fast_id" in fast
        assert "name" in fast
        assert "is_active" in fast


# ── Biometric Parser Tests ───────────────────────────────────────────

class TestParseRecentBiometrics:
    """Tests for _parse_recent_biometrics instance method."""

    # Shape of a live response, values and ids synthetic. Two entries, newest
    # first: weight 199.6 lbs on 2026-04-30 (carries a Short, Integer and
    # Time) and body fat 20.2 % on 2026-01-05, whose Integer is the
    # back-reference -5 to the first entry's.
    SAMPLE_RESPONSE = (
        '//OK[1234567,13,0,0,-5,0,0,0,0,8,4,"BQedOO",0,2026,1,5,3,20.2,2,'
        '1234567,2,0,0,16,7,0,0,6,0,0,10,0,5,1,4,"BdaNRz",0,2026,4,30,3,'
        '199.6,2,2,1,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.biometrics.Biometric/2989635787",'
        '"com.cronometer.shared.entries.models.Day/782579793","{}",'
        '"java.lang.Short/551743396","java.lang.Integer/3438268394",'
        '"com.cronometer.shared.entries.models.Time/1552252503"],0,7]'
    )

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c.user_id = "2107848"
        return c

    def test_returns_empty_for_invalid(self):
        c = self._make_client()
        assert c._parse_recent_biometrics("//EX[err]") == []

    def test_returns_empty_when_no_biometric_type(self):
        c = self._make_client()
        raw = '//OK[1,2,["java.util.ArrayList/4159755760"],0,7]'
        assert c._parse_recent_biometrics(raw) == []

    def test_parses_biometric_entries(self):
        c = self._make_client()
        assert c._parse_recent_biometrics(self.SAMPLE_RESPONSE) == [
            {
                "biometric_id": "BdaNRz",
                "metric_id": 2,
                "metric_name": "weight",
                "unit": "lbs",
                "value": 199.6,
                "date": "2026-04-30",
            },
            {
                "biometric_id": "BQedOO",
                "metric_id": 13,
                "metric_name": "body_fat",
                "unit": "%",
                "value": 20.2,
                "date": "2026-01-05",
            },
        ]

    def test_unknown_metric_has_no_name(self):
        c = self._make_client()
        raw = self.SAMPLE_RESPONSE.replace("1234567,13,", "1234567,99,")
        entry = c._parse_recent_biometrics(raw)[1]
        assert entry["metric_id"] == 99
        assert entry["metric_name"] is None
        assert entry["unit"] is None

    def test_empty_list(self):
        c = self._make_client()
        raw = (
            '//OK[0,1,["java.util.ArrayList/4159755760",'
            '"com.cronometer.shared.biometrics.Biometric/2989635787"],0,7]'
        )
        assert c._parse_recent_biometrics(raw) == []

    def test_raises_on_unexpected_layout(self):
        c = self._make_client()
        raw = self.SAMPLE_RESPONSE.replace("//OK[1234567,", "//OK[1234567,1,")
        with pytest.raises(ValueError):
            c._parse_recent_biometrics(raw)


# ── Repeated Items Parser Tests ──────────────────────────────────────

class TestParseRepeatedItems:
    """Tests for _parse_repeated_items static parser."""

    # Captured from research: single Wasa crispbread item
    SAMPLE_RESPONSE = (
        '//OK[0,1055762,461776,658384,1,4,0,1,3,1,1,3.0,2,1,1,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.repeatitems.RepeatItem/477684891",'
        '"java.lang.Integer/3438268394",'
        '"Wasa, Crispbread, Multi Grain"],0,7]'
    )

    EMPTY_RESPONSE = (
        '//OK[0,1,["java.util.ArrayList/4159755760"],0,7]'
    )

    def test_parses_single_item(self):
        result = CronometerClient._parse_repeated_items(self.SAMPLE_RESPONSE)
        assert len(result) == 1

    # Coffee item, which the old heuristic parser got wrong: it scanned for
    # ints > 10000 and this food's food_source_id is 5828, so it found only
    # two of the three ids and left repeat_item_id as 0 - making
    # delete_repeat_item unable to target it.
    COFFEE_RESPONSE = (
        '//OK[0,16104,5828,658545,0,4,0,6,3,5,3,4,3,3,3,2,3,1,3,0,3,7,1,12.0,2,1,1,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.repeatitems.RepeatItem/477684891",'
        '"java.lang.Integer/3438268394",'
        '"Beverages, Coffee, Brewed, Prepared with Tap Water"],0,7]'
    )

    def test_item_fields(self):
        """Ids verified against live food search, not against the old parser.

        The old test asserted food_source_id == 1055762, which is actually
        this food's food_id. Searching Cronometer for "Wasa, Crispbread,
        Multi Grain" returns food_source_id=461776, food_id=1055762.
        """
        result = CronometerClient._parse_repeated_items(self.SAMPLE_RESPONSE)
        item = result[0]
        assert item["food_name"] == "Wasa, Crispbread, Multi Grain"
        assert item["food_source_id"] == 461776
        assert item["food_id"] == 1055762
        assert item["repeat_item_id"] == 658384
        assert item["quantity"] == 3.0
        assert item["days_of_week"] == [1]
        # diary_group is deliberately absent: the response does not echo it.
        assert "diary_group" not in item

    def test_low_food_source_id_still_yields_an_id(self):
        """Regression: coffee's food_source_id (5828) broke the old heuristic."""
        item = CronometerClient._parse_repeated_items(self.COFFEE_RESPONSE)[0]
        assert item["repeat_item_id"] == 658545
        assert item["food_source_id"] == 5828      # verified via food search
        assert item["food_id"] == 16104            # verified via food search
        assert item["quantity"] == 12.0
        assert item["days_of_week"] == [0, 1, 2, 3, 4, 5, 6]

    # Real two-item response. The second item's day is the GWT back-reference
    # "-5" (one token, not a type-ref/value pair); miscounting it desynced the
    # parser and produced food_source_id as the repeat_item_id.
    TWO_ITEM_RESPONSE = (
        '//OK[0,66395420,24272784,852756,1,5,0,-5,1,1,2.0,2,0,16104,5828,658545,'
        '0,4,0,6,3,5,3,4,3,3,3,2,3,1,3,0,3,7,1,12.0,2,2,1,'
        '["java.util.ArrayList/4159755760",'
        '"com.cronometer.shared.repeatitems.RepeatItem/477684891",'
        '"java.lang.Integer/3438268394",'
        '"Beverages, Coffee, Brewed, Prepared with Tap Water",'
        '"Safe Catch, Wild Elite Pure Tuna"],0,7]'
    )

    def test_parses_two_items_with_back_reference(self):
        items = CronometerClient._parse_repeated_items(self.TWO_ITEM_RESPONSE)
        assert len(items) == 2

        coffee, tuna = items
        assert coffee["repeat_item_id"] == 658545
        assert coffee["food_source_id"] == 5828
        assert coffee["food_id"] == 16104

        # Ids confirmed live: this item was created with exactly these values
        # and deleted afterwards using the id parsed here.
        assert tuna["food_name"] == "Safe Catch, Wild Elite Pure Tuna"
        assert tuna["repeat_item_id"] == 852756
        assert tuna["food_source_id"] == 24272784
        assert tuna["food_id"] == 66395420
        assert tuna["quantity"] == 2.0

    def test_back_referenced_day_is_none_not_a_guess(self):
        tuna = CronometerClient._parse_repeated_items(self.TWO_ITEM_RESPONSE)[1]
        assert tuna["days_of_week"] == [None]

    def test_repeat_item_id_is_never_silently_zero(self):
        """A zero id is unusable: delete_repeat_item cannot target it."""
        for raw in (self.SAMPLE_RESPONSE, self.COFFEE_RESPONSE):
            for item in CronometerClient._parse_repeated_items(raw):
                assert item["repeat_item_id"], "id must be usable for deletion"

    def test_returns_empty_for_invalid(self):
        assert CronometerClient._parse_repeated_items("//EX[err]") == []

    def test_returns_empty_for_no_items(self):
        assert CronometerClient._parse_repeated_items(self.EMPTY_RESPONSE) == []

    def test_returns_empty_when_no_repeat_type(self):
        raw = '//OK[1,2,["java.util.ArrayList/4159755760"],0,7]'
        assert CronometerClient._parse_repeated_items(raw) == []


# ── Copy Day / Set Day Complete Tests ────────────────────────────────

class TestCopyDay:
    """Tests for copy_day client method."""

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c._authenticated = True
        c.nonce = "testnonce"
        c.user_id = "2107848"
        c.gwt_header = "AAAA"
        c.session = MagicMock()
        return c

    def test_success_returns_true(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[0,1,["java.util.ArrayList/4159755760"],0,7]',
                raise_for_status=lambda: None,
            )
        )
        result = c.copy_day(date(2026, 3, 7), date(2026, 3, 8))
        assert result is True

    def test_body_contains_dates(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[0,1,["java.util.ArrayList/4159755760"],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.copy_day(date(2026, 3, 14), date(2026, 3, 15))
        call_body = c.session.post.call_args[1].get("data", "")
        # Source date: day|month|year
        assert "|14|3|2026|" in call_body
        # Destination date: day|month|year
        assert "|15|3|2026|" in call_body

    def test_body_contains_user_id(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[0,1,["java.util.ArrayList/4159755760"],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.copy_day(date(2026, 3, 7), date(2026, 3, 8))
        call_body = c.session.post.call_args[1].get("data", "")
        assert "2107848" in call_body

    def test_failure_raises(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//EX[copy failed]',
                raise_for_status=lambda: None,
            )
        )
        with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
            c.copy_day(date(2026, 3, 7), date(2026, 3, 8))

    def test_body_contains_copy_day_method(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[0,1,["java.util.ArrayList/4159755760"],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.copy_day(date(2026, 3, 7), date(2026, 3, 8))
        call_body = c.session.post.call_args[1].get("data", "")
        assert "copyDay" in call_body


class TestSetDayComplete:
    """Tests for set_day_complete client method."""

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c._authenticated = True
        c.nonce = "testnonce"
        c.user_id = "2107848"
        c.gwt_header = "AAAA"
        c.session = MagicMock()
        return c

    def test_success_returns_true(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        result = c.set_day_complete(date(2026, 3, 8), complete=True)
        assert result is True

    def test_complete_true_sends_1(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.set_day_complete(date(2026, 3, 8), complete=True)
        call_body = c.session.post.call_args[1].get("data", "")
        # The body should end with ...|year|1| (complete=True → "1")
        assert call_body.endswith("|1|") or "|2026|1|" in call_body

    def test_complete_false_sends_0(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.set_day_complete(date(2026, 3, 8), complete=False)
        call_body = c.session.post.call_args[1].get("data", "")
        assert call_body.endswith("|0|") or "|2026|0|" in call_body

    def test_failure_raises(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//EX[failed]',
                raise_for_status=lambda: None,
            )
        )
        with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
            c.set_day_complete(date(2026, 3, 8))

    def test_body_contains_method_name(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.set_day_complete(date(2026, 3, 8))
        call_body = c.session.post.call_args[1].get("data", "")
        assert "setDayComplete" in call_body


# ── Repeat Item Client Method Tests ──────────────────────────────────

class TestAddRepeatItem:
    """Tests for add_repeat_item client method."""

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c._authenticated = True
        c.nonce = "testnonce"
        c.user_id = "2107848"
        c.gwt_header = "AAAA"
        c.session = MagicMock()
        return c

    def test_success_returns_true(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        result = c.add_repeat_item(
            food_source_id=1055762,
            food_id=1055762,
            quantity=1.0,
            food_name="Wasa Crispbread",
        )
        assert result is True

    def test_body_contains_method_and_food_name(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.add_repeat_item(
            food_source_id=1055762,
            food_id=1055762,
            quantity=1.0,
            food_name="Wasa Crispbread",
        )
        call_body = c.session.post.call_args[1].get("data", "")
        assert "addRepeatItem" in call_body
        assert "Wasa Crispbread" in call_body

    def test_defaults_to_all_days(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.add_repeat_item(
            food_source_id=1055762,
            food_id=1055762,
            quantity=1.0,
            food_name="Test",
        )
        call_body = c.session.post.call_args[1].get("data", "")
        # 7 days → day_count=7
        assert "|7|" in call_body

    def test_custom_days(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.add_repeat_item(
            food_source_id=1055762,
            food_id=1055762,
            quantity=1.0,
            food_name="Test",
            days_of_week=[1, 3, 5],  # Mon, Wed, Fri
        )
        call_body = c.session.post.call_args[1].get("data", "")
        # 3 days
        assert "|3|" in call_body

    def test_failure_raises(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//EX[failed]',
                raise_for_status=lambda: None,
            )
        )
        with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
            c.add_repeat_item(
                food_source_id=1055762,
                food_id=1055762,
                quantity=1.0,
                food_name="Test",
            )


class TestDeleteRepeatItem:
    """Tests for delete_repeat_item client method."""

    def _make_client(self):
        c = CronometerClient(username="t@t.com", password="pw")
        c._authenticated = True
        c.nonce = "testnonce"
        c.user_id = "2107848"
        c.gwt_header = "AAAA"
        c.session = MagicMock()
        return c

    def test_success_returns_true(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        result = c.delete_repeat_item(658384)
        assert result is True

    def test_body_contains_id(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//OK[[],0,7]',
                raise_for_status=lambda: None,
            )
        )
        c.delete_repeat_item(658384)
        call_body = c.session.post.call_args[1].get("data", "")
        assert "deleteRepeatItem" in call_body
        assert "658384" in call_body

    def test_failure_raises(self):
        c = self._make_client()
        c.session.post = MagicMock(
            return_value=MagicMock(
                text='//EX[not found]',
                raise_for_status=lambda: None,
            )
        )
        with pytest.raises(RuntimeError, match="GWT-RPC call failed"):
            c.delete_repeat_item(999999)


class TestAddBiometric:
    def test_id_with_gwt_long_chars(self):
        """GWT long ids use A-Z a-z 0-9 $ _; all must survive parsing."""
        c = CronometerClient(username="test@x.com", password="pw")
        c._authenticated = True
        c.nonce = "n"
        c.user_id = "42"
        c.session.post = MagicMock(return_value=MagicMock(
            text='//OK["B$x_9P",[],0,7]', raise_for_status=lambda: None,
        ))
        assert c.add_biometric("weight", 150, date(2000, 1, 1)) == "B$x_9P"
