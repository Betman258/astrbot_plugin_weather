import asyncio
import importlib
import inspect
import json
import logging
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


def load_plugin():
    registered = {"llm_tool": {}, "command": {}}

    def register(kind):
        def decorator(name):
            def remember(function):
                registered[kind][name] = function
                return function

            return remember

        return decorator

    class Star:
        def __init__(self, context, config=None):
            pass

    package = ModuleType("weather_plugin_under_test")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    astrbot = ModuleType("astrbot")
    astrbot.logger = logging.getLogger("weather_plugin_under_test")
    event = ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = SimpleNamespace(**{kind: register(kind) for kind in registered})
    star = ModuleType("astrbot.api.star")
    star.Star = Star
    star.Context = object
    star.StarTools = SimpleNamespace(get_data_dir=lambda: None)

    modules = {
        package.__name__: package,
        "astrbot": astrbot,
        "astrbot.api": ModuleType("astrbot.api"),
        "astrbot.api.event": event,
        "astrbot.api.star": star,
    }
    with patch.dict(sys.modules, modules):
        main = importlib.import_module(f"{package.__name__}.main")
        providers = importlib.import_module(f"{package.__name__}.providers")
    return main, providers, registered


main, providers, registered_tools = load_plugin()


class Event:
    def __init__(self, sender_id):
        self.sender_id = sender_id

    def get_sender_id(self):
        return self.sender_id


def cn_location(name, region):
    station = {"深圳": "101280601", "杭州": "101210101", "伦敦": "106010100"}
    return {
        "source": "cn",
        "name": name,
        "region": region,
        "display": f"{name}（{region}）",
        "place": f"{name}（{region}）",
        "station_id": station.get(name, "101010300"),
    }


def om_location(name, region=""):
    return {
        "source": "om",
        "name": name,
        "admin1": region,
        "display": f"{region} {name}".strip(),
        "lat": 51.51,
        "lon": -0.13,
    }


def cn_index(*, current=None, alerts=()):
    daily = [{"fa": "00", "fb": "01", "fc": "21", "fd": "12"}] * 3
    return (
        f"var dataSK = {json.dumps(current)};"
        f"var fc = {json.dumps({'f': daily})};"
        f"var alarmDZ = {json.dumps({'w': list(alerts)})};"
    ).encode()


class WeatherPluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(main.StarTools, "get_data_dir", return_value=self.data_dir))
        self.network = self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected network request"))
        )
        self.addCleanup(self.network.assert_not_called)
        self.plugin = main.WeatherPlugin(object(), {})
        self.user_a = Event("user-a")
        self.user_b = Event("user-b")

    async def test_registers_three_coroutine_tools_and_no_commands(self):
        names = {"get_weather", "get_air_quality", "set_user_city"}
        self.assertEqual(set(registered_tools["llm_tool"]), names)
        self.assertEqual(registered_tools["command"], {})
        for name in names:
            with self.subTest(tool=name):
                function = registered_tools["llm_tool"][name]
                self.assertTrue(inspect.iscoroutinefunction(function))
                self.assertFalse(inspect.isasyncgenfunction(function))
                self.assertIsInstance(await getattr(self.plugin, name)(self.user_a), str)

    async def test_concurrent_city_binding_persists_and_clear_stays_cleared(self):
        async def locate(city):
            await asyncio.sleep(0)
            return [cn_location(city, {"深圳": "广东", "杭州": "浙江"}[city])]

        with patch.object(providers.Providers, "_cn_lookup", side_effect=locate):
            saved_a, saved_b = await asyncio.gather(
                self.plugin.set_user_city(self.user_a, action="set", city="深圳"),
                self.plugin.set_user_city(self.user_b, action="set", city="杭州"),
            )
        self.assertIn("深圳", saved_a)
        self.assertIn("杭州", saved_b)
        self.assertTrue((self.data_dir / "user_cities.json").is_file())
        reloaded = main.WeatherPlugin(object(), {})
        with patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "21"})):
            self.assertIn("深圳", await reloaded.get_weather(self.user_a))
            self.assertIn("杭州", await reloaded.get_weather(self.user_b))
            self.assertIn("城市名称", await reloaded.set_user_city(self.user_a, action="set"))
            self.assertIn("深圳", await reloaded.get_weather(self.user_a))
            self.assertIn("已清除", await reloaded.set_user_city(self.user_a, action="clear"))
            (self.data_dir / "store.json").write_text(
                json.dumps({"user_city": {"user-a": cn_location("深圳", "广东")}}), encoding="utf-8"
            )
            restarted = main.WeatherPlugin(object(), {})
            self.assertIn("请询问用户", await restarted.get_weather(self.user_a))
            self.assertIn("杭州", await restarted.get_weather(self.user_b))

    async def test_ambiguous_city_prompts_for_confirmation_without_saving(self):
        candidates = [
            {**cn_location("朝阳", f"候选{i:02d}"), "station_id": str(101010300 + i)}
            for i in range(1, 11)
        ]
        with patch.object(providers.Providers, "_cn_lookup", return_value=candidates):
            answer = await self.plugin.set_user_city(self.user_a, city="朝阳")
        self.assertIn("确认", answer)
        self.assertEqual(sum(line.startswith("- ") for line in answer.splitlines()), 8)
        self.assertFalse((self.data_dir / "user_cities.json").exists())

    async def test_explicit_region_tries_other_sources_instead_of_using_wrong_city(self):
        wrong = cn_location("朝阳", "辽宁省朝阳市")
        right = om_location("朝阳区", "北京市")
        response = {"current": {"time": "2026-12-10T12:00", "temperature_2m": 10, "weather_code": 0}}
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[wrong]),
            patch.object(providers.Providers, "_cn_realtime") as wrong_city,
            patch.object(providers.Providers, "_om_lookup", return_value=[right]) as alternate,
            patch.object(providers, "_aget_json", return_value=response),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="北京朝阳")
        wrong_city.assert_not_awaited()
        alternate.assert_awaited()
        self.assertIn("Open-Meteo", answer)
        self.assertNotIn("辽宁", answer)

    async def test_explicit_region_fails_when_all_candidates_are_wrong(self):
        wrong = cn_location("朝阳", "辽宁省朝阳市")
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[wrong]),
            patch.object(providers.Providers, "_cn_realtime") as wrong_city,
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("朝阳", "辽宁")]),
            patch.object(providers.Providers, "_om_realtime") as wrong_alternate,
        ):
            answer = await self.plugin.get_weather(self.user_a, city="北京市朝阳区")
        wrong_city.assert_not_awaited()
        wrong_alternate.assert_not_awaited()
        self.assertIn("城市名称", answer)

    async def test_qualified_search_retries_the_known_locality_without_guessing(self):
        right = cn_location("朝阳区", "北京市")

        async def locate(query):
            return [right] if query == "朝阳" else []

        with (
            patch.object(providers.Providers, "_cn_lookup", side_effect=locate) as lookup,
            patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "21"})),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="北京朝阳")
        self.assertEqual([call.args[0] for call in lookup.await_args_list], ["北京朝阳", "朝阳"])
        self.assertIn("朝阳区", answer)

    async def test_bound_city_and_direct_input_share_weather_cache(self):
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("深圳", "广东")]),
            patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "22"})) as request,
        ):
            await self.plugin.set_user_city(self.user_a, city="深圳")
            explicit = await self.plugin.get_weather(self.user_a, city="深圳")
            bound = await self.plugin.get_weather(self.user_a)
        self.assertEqual(explicit, bound)
        self.assertIn("22", bound)
        request.assert_awaited_once()

    async def test_qualified_district_retains_first_character_of_name(self):
        location = cn_location("市中区", "山东省济南市")

        async def locate(query):
            return [location] if query == "市中" else []

        with (
            patch.object(providers.Providers, "_cn_lookup", side_effect=locate) as lookup,
            patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "22"})),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="山东省济南市市中区")
        self.assertIn("市中区", answer)
        self.assertEqual([call.args[0] for call in lookup.await_args_list], ["山东省济南市市中区", "市中"])

    async def test_fallback_rejects_same_city_and_county_names_in_different_province(self):
        bound = cn_location("清河", "辽宁省同名市")
        wrong = {**om_location("清河", "河北省"), "admin2": "同名市"}
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[bound]),
            patch.object(providers.Providers, "_om_lookup", return_value=[wrong]),
            patch.object(providers.Providers, "_om_realtime") as wrong_city,
            patch.object(providers, "_aget_bytes", return_value=cn_index()),
        ):
            self.assertIn("已将", await self.plugin.set_user_city(self.user_a, city="清河"))
            for city in ("清河", ""):
                answer = await self.plugin.get_weather(self.user_a, city=city)
                self.assertIn("辽宁", answer)
                self.assertIn("仅有日预报", answer)
        wrong_city.assert_not_awaited()

    async def test_warning_expires_while_weather_data_remains_cached(self):
        first = datetime(2026, 12, 10, 12, tzinfo=timezone(timedelta(hours=8)))
        expire_time = "2026-12-10T04:01:00Z"
        active = {"title": "大风蓝色预警", "text": "预计阵风七级。", "expireTime": expire_time}
        response = cn_index(current={"temp": "21"}, alerts=[active])
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("朝阳", "北京")]),
            patch.object(providers, "_aget_bytes", return_value=response) as request,
            patch.object(self.plugin.weather, "_now", return_value=first) as now,
        ):
            self.assertIn("大风蓝色预警", await self.plugin.get_weather(self.user_a, city="朝阳"))
            active_data = await self.plugin.weather.query("current", "朝阳")
            self.assertEqual(active_data["alarms"][0]["expire_time"], expire_time)
            now.return_value = first + timedelta(minutes=1)
            self.assertNotIn("大风蓝色预警", await self.plugin.get_weather(self.user_a, city="朝阳"))
        request.assert_awaited_once()

    async def test_qweather_current_keeps_warning_details_and_skips_air_request(self):
        plugin = main.WeatherPlugin(object(), {
            "qweather_api_key": "test-key", "qweather_api_host": "test.invalid",
        })
        expires = "2026-12-10T12:30:00+08:00"
        calls = []

        async def respond(url, params, *args, **kwargs):
            calls.append((url, params))
            if "/weather/v1/current/" in url:
                return {"condition": {"text": "晴"}, "temperature": {"value": 20}}
            if "/weather/v1/daily/" in url:
                return {"days": []}
            if "/weatheralert/v1/current/" in url:
                return {"alerts": [{
                    "headline": "大风蓝色预警", "expireTime": expires,
                    "description": "预计阵风七级。", "instruction": "关好门窗。",
                }]}
            raise AssertionError(f"Unexpected QWeather endpoint: {url}")

        location = {**om_location("北京"), "source": "qw"}
        with (
            patch.object(providers.Providers, "_qw_lookup", return_value=[location]),
            patch.object(providers, "_aget_json", side_effect=respond),
            patch.object(plugin.weather, "_now", return_value=datetime(2026, 12, 10, 4, tzinfo=timezone.utc)),
        ):
            answer = await plugin.get_weather(self.user_a, city="北京")
            active_data = await plugin.weather.query("current", "北京")
        self.assertEqual(len(calls), 3)
        daily_params = next(params for url, params in calls if "/weather/v1/daily/" in url)
        self.assertEqual(str(daily_params["days"]), "3")
        self.assertIn("大风蓝色预警", answer)
        self.assertIn("12:30", answer)
        self.assertIn("关好门窗。", answer)
        self.assertEqual(active_data["alarms"][0]["expire_time"], expires)

    async def test_forecast_only_cn_yields_to_open_meteo_current(self):
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("伦敦", "英国")]),
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("伦敦", "英国")]),
            patch.object(providers, "_aget_bytes", return_value=cn_index()) as cn_request,
            patch.object(
                providers,
                "_aget_json",
                return_value={"current": {"time": "2026-12-10T04:00", "temperature_2m": 19, "weather_code": 0}},
            ) as om_request,
        ):
            answer = await self.plugin.get_weather(self.user_a, city="伦敦")
            self.assertEqual(answer, await self.plugin.get_weather(self.user_a, city="伦敦"))
        cn_request.assert_awaited_once()
        om_request.assert_awaited_once()
        self.assertEqual(om_request.await_args.args[0], providers.OM_FORECAST_URL)
        self.assertIn("Open-Meteo", answer)
        self.assertIn("19", answer)
        self.assertNotIn("仅有日预报", answer)

    async def test_marks_forecast_only_when_no_source_has_current_data(self):
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("伦敦", "英国")]),
            patch.object(providers.Providers, "_om_lookup", return_value=[]),
            patch.object(providers, "_aget_bytes", return_value=cn_index()),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="伦敦")
        self.assertIn("仅有日预报", answer)
        self.assertIn("中国天气网", answer)

    async def test_open_meteo_requests_and_returns_ten_forecast_days(self):
        start = date(2026, 12, 10)
        dates = [(start + timedelta(days=i)).isoformat() for i in range(10)]
        response = {
            "daily": {
                "time": dates,
                "weather_code": [0] * 10,
                "temperature_2m_min": [12] * 10,
                "temperature_2m_max": [21] * 10,
                "precipitation_probability_max": [0] * 10,
            },
        }
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[]),
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("伦敦")]),
            patch.object(providers, "_aget_json", return_value=response) as request,
        ):
            answer = await self.plugin.get_weather(self.user_a, city="伦敦", view="daily", days=10)
        self.assertEqual(request.await_args.args[1]["forecast_days"], 10)
        self.assertEqual(sum("12～21°C" in line for line in answer.splitlines()), 10)

    async def test_open_meteo_uses_us_aqi_without_chinese_category_or_local_advice(self):
        response = {"current": {"time": "2026-12-10T04:00", "us_aqi": 170, "pm2_5": 12}}
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[]),
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("伦敦")]),
            patch.object(providers, "_aget_json", return_value=response),
        ):
            answer = await self.plugin.get_air_quality(self.user_a, city="伦敦")
        self.assertIn("US", answer)
        self.assertIn("170", answer)
        self.assertIn("PM2.5", answer)
        self.assertNotIn("中度污染", answer)
        self.assertNotIn("健康建议", answer)

    async def test_hourly_rain_names_date_and_timezone_on_first_line(self):
        start = datetime(2026, 12, 10, 23)
        times = [(start + timedelta(hours=i)).isoformat(timespec="minutes") for i in range(24)]
        response = {
            "timezone": "Asia/Shanghai",
            "hourly": {
                "time": times,
                "precipitation": [0] * 24,
                "precipitation_probability": [0] * 24,
                "weather_code": [0] * 24,
            },
        }
        with (
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("上海")]),
            patch.object(providers, "_aget_json", return_value=response) as request,
        ):
            answer = await self.plugin.get_weather(self.user_a, city="上海", view="hourly_rain")
        self.assertEqual(request.await_args.args[1]["forecast_hours"], 24)
        self.assertIn("2026-12-10", answer.splitlines()[0])
        self.assertIn("Asia/Shanghai", answer.splitlines()[0])
        self.assertIn("23:00", answer)
        self.assertIn("00:00", answer)
