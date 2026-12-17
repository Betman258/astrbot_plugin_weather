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
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("weather_plugin_under_test")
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
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.star": star,
    }
    with patch.dict(sys.modules, modules):
        main = importlib.import_module(f"{package.__name__}.main")
        providers = importlib.import_module(f"{package.__name__}.providers")
        weather = importlib.import_module(f"{package.__name__}.weather")
    return main, providers, weather, registered


main, providers, weather, registered_tools = load_plugin()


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


def cn_index(*, current=None, alerts=(), forecast=True):
    daily = [{"fa": "00", "fb": "01", "fc": "21", "fd": "12"}] * 3 if forecast else []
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

    async def test_registers_two_coroutine_tools_and_no_commands(self):
        names = {"get_weather", "set_user_city"}
        self.assertEqual(set(registered_tools["llm_tool"]), names)
        self.assertEqual(registered_tools["command"], {})
        for name in names:
            with self.subTest(tool=name):
                function = registered_tools["llm_tool"][name]
                self.assertTrue(inspect.iscoroutinefunction(function))
                self.assertFalse(inspect.isasyncgenfunction(function))
                self.assertIsInstance(await getattr(self.plugin, name)(self.user_a), str)

    def test_save_tool_requires_an_explicit_request_or_confirmation(self):
        description = inspect.getdoc(registered_tools["llm_tool"]["set_user_city"])
        self.assertIn("明确要求记住或设为默认城市", description)
        self.assertIn("确认了保存提示", description)
        self.assertIn("“我住深圳”等日常提及", description)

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
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=candidates),
            patch.object(providers.Providers, "_cn_realtime") as fetch,
        ):
            answer = await self.plugin.set_user_city(self.user_a, city="朝阳")
            self.assertEqual(answer, await self.plugin.get_weather(self.user_a, city="朝阳"))
        fetch.assert_not_awaited()
        self.assertIn("城市名：朝阳，所属地区：候选01", answer)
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

    def test_explicit_province_and_city_with_same_name_match_separately(self):
        region = "吉林省 / 吉林市"
        candidates = (
            (cn_location("某区", "吉林省长春市"), False),
            ({**om_location("某区", "吉林"), "admin2": "长春"}, False),
            (cn_location("某区", "吉林省吉林市"), True),
            ({**om_location("某区", "吉林"), "admin2": "吉林"}, True),
            (om_location("某区", "吉林"), True),
        )
        for location, expected in candidates:
            with self.subTest(location=location):
                self.assertEqual(weather._matches_region(region, location), expected)

    async def test_qualified_search_uses_only_the_known_locality(self):
        right = cn_location("朝阳区", "北京市")

        async def locate(query):
            return [right] if query == "朝阳" else []

        with (
            patch.object(providers.Providers, "_cn_lookup", side_effect=locate) as lookup,
            patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "21"})),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="北京朝阳")
        self.assertEqual([call.args[0] for call in lookup.await_args_list], ["朝阳"])
        self.assertIn("朝阳区", answer)

    async def test_confirmed_city_distinguishes_city_and_county_with_same_name(self):
        city = cn_location("朝阳市", "辽宁省")
        county = cn_location("朝阳县", "辽宁省朝阳市")
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[county, city]),
            patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "21"})),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="朝阳市", region="辽宁")
        self.assertIn("朝阳市", answer)
        self.assertIn("温度：21°C", answer)

    async def test_qualified_district_retains_first_character_of_name(self):
        location = cn_location("市中区", "山东省济南市")

        async def locate(query):
            return [location] if query == "市中区" else []

        with (
            patch.object(providers.Providers, "_cn_lookup", side_effect=locate) as lookup,
            patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "22"})),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="山东省济南市市中区")
        self.assertIn("市中区", answer)
        self.assertEqual([call.args[0] for call in lookup.await_args_list], ["市中区"])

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
            patch.object(providers, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2026, 12, 10, 4, tzinfo=timezone.utc)
            answer = await plugin.get_weather(self.user_a, city="北京")
        self.assertEqual(len(calls), 3)
        daily_params = next(params for url, params in calls if "/weather/v1/daily/" in url)
        self.assertEqual(str(daily_params["days"]), "3")
        self.assertIn("大风蓝色预警", answer)
        self.assertIn("12:30", answer)
        self.assertIn("关好门窗。", answer)
        self.assertIn("大风蓝色预警（来源：和风天气）", answer)

    async def test_forecast_only_cn_yields_to_open_meteo_current(self):
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("伦敦", "英国")]),
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("伦敦", "英国")]),
            patch.object(
                providers, "_aget_bytes", return_value=cn_index(alerts=({"title": "大风蓝色预警"},)),
            ) as cn_request,
            patch.object(
                providers,
                "_aget_json",
                return_value={"current": {"time": "2026-12-10T04:00", "temperature_2m": 19, "weather_code": 0}},
            ) as om_request,
        ):
            answer = await self.plugin.get_weather(self.user_a, city="伦敦")
            self.assertEqual(answer, await self.plugin.get_weather(self.user_a, city="伦敦"))
        self.assertEqual(cn_request.await_count, 2)
        self.assertEqual(om_request.await_count, 2)
        self.assertEqual(om_request.await_args.args[0], providers.OM_FORECAST_URL)
        self.assertIn("Open-Meteo", answer)
        self.assertIn("19", answer)
        self.assertIn("大风蓝色预警（来源：中国天气网）", answer)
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

    async def test_china_weather_supplements_and_formats_sun(self):
        city = cn_location("杭州", "浙江")
        dates = ["2026-12-30", "2026-12-31", "2027-01-01"]
        china_dates = ["2026-12-30", "12/31", ""]
        china = {
            "sk": {"temp": "21"}, "dz": {}, "zs": {}, "alarms": [],
            "fc": [{"fa": "00", "fi": day} for day in china_dates],
        }
        meteo = {"daily": {
            "time": dates,
            "sunrise": [f"{day}T07:0{i}" for i, day in enumerate(dates)],
            "sunset": [f"{day}T17:0{i}" for i, day in enumerate(dates)],
        }}
        for kind in ("current", "daily"):
            with (
                self.subTest(kind=kind),
                patch.object(providers.Providers, "_cn_index", return_value=china),
                patch.object(providers.Providers, "_om_lookup", return_value=[om_location("杭州", "浙江")]),
                patch.object(providers, "_aget_json", return_value=meteo) as request,
                patch.object(weather, "datetime", wraps=datetime) as clock,
            ):
                clock.now.return_value = datetime(2026, 12, 30, 12)
                data = await self.plugin.weather.query(kind, city, days=3)
                result = weather.format_result(kind, data)
                self.assertIn("数据来源：中国天气网", result)
                entries = [data["today"], *data["days"]] if kind == "current" else data["days"]
                for i, (entry, iso_date) in enumerate(zip(entries, dates, strict=True)):
                    phase = weather._moon_phase_name(date.fromisoformat(iso_date), timezone(timedelta(hours=8)))
                    self.assertEqual(entry["moon_phase"], phase)
                    self.assertIn(f"日出 07:0{i} · 日落 17:0{i}，{phase}", result)
                self.assertEqual(request.await_count, 1)
                params = request.await_args.args[1]
                self.assertEqual(params["forecast_days"], 3)
                self.assertIn("sunrise,sunset", params["daily"])

    def test_offline_moon_phase_matches_known_dates_and_handles_year_boundary(self):
        china_time = timezone(timedelta(hours=8))
        self.assertEqual(weather._moon_phase_name(date(2024, 4, 9), china_time), "新月")
        self.assertEqual(weather._moon_phase_name(date(2024, 4, 24), china_time), "满月")
        self.assertEqual(weather._moon_day_date({"date": "01/01"}, date(2026, 12, 31)), date(2027, 1, 1))
        self.assertEqual(weather._moon_day_date({"date": "02/30"}, date(2027, 2, 28)), date(2027, 2, 28))

    async def test_qweather_renders_astro_and_uv_without_replacing_provider_moon(self):
        service = weather.WeatherService("test-key", "test.invalid")
        city = om_location("北京")
        rows = [
            {
                "forecastStartTime": "2024-04-09T00:00+08:00",
                "astro": {
                    "sunrise": "2024-04-09T06:00+08:00",
                    "moonPhase": {"name": "满月"},
                    "moonrise": "2024-04-09T18:05+08:00",
                    "moonset": "2024-04-09T05:06+08:00",
                },
                "uvIndex": 0,
            },
            {"astro": {"sunrise": "2024-04-10T06:00+08:00", "moonPhase": "蛾眉月"},
             "daytime": {"uvIndex": "4.2"}},
            {"astro": {"sunrise": "2024-04-11T06:00+08:00", "moonPhase": {"text": "盈凸月"}},
             "uvIndexMax": 6},
        ]
        with patch.object(providers, "_aget_json", return_value={"days": rows}) as request:
            data = await service.query("daily", city, days=3)
        self.assertEqual(request.await_count, 1)
        self.assertIn("/weather/v1/daily/", request.await_args.args[0])
        self.assertEqual(data["days"][0]["moon_phase"], "满月")
        self.assertEqual(data["days"][0]["moon_times"], "月出 18:05 · 月落 05:06")
        output = weather.format_result("daily", data)
        self.assertIn("紫外线 0，满月 · 月出 18:05 · 月落 05:06", output)
        self.assertIn("紫外线 4.2，蛾眉月", output)
        self.assertIn("紫外线 6，盈凸月", output)

    async def test_qweather_moonrise_gets_offline_phase_when_provider_phase_is_missing(self):
        service = weather.WeatherService("test-key", "test.invalid")
        response = {"days": [{
            "forecastStartTime": "2024-04-09T00:00+08:00",
            "astro": {"sunrise": "2024-04-09T06:00+08:00", "moonrise": "2024-04-09T18:00+08:00"},
        }]}
        with patch.object(providers.Providers, "_qw_get", return_value=response):
            data = await service.query("daily", om_location("北京"), days=1)
        self.assertEqual(data["days"][0]["moon_phase"], "新月")
        self.assertEqual(data["days"][0]["moon_times"], "月出 18:00")
        self.assertIn("新月 · 月出 18:00", weather.format_result("daily", data))

    async def test_sun_supplement_keeps_existing_values_and_forecast_slots(self):
        city = cn_location("杭州", "浙江")
        sun = [{"date": "12/30", "sun": "日出 07:00"}, {"date": "12/31", "sun": "日出 07:01"}]
        for primary, expected_days, expected_sun in (
            ({"today": {"label": "今日"}}, 1, "日出 07:00"),
            ({"days": [{"label": "明天"}]}, 2, "日出 07:01"),
            ({"today": {"sun": "已有"}, "days": [{"date": "12/30"}]}, 2, "日出 07:00"),
        ):
            with (
                self.subTest(primary=primary),
                patch.object(providers.Providers, "_cn_realtime", return_value=primary),
                patch.object(providers.Providers, "_om_lookup", return_value=[om_location("杭州", "浙江")]),
                patch.object(providers.Providers, "_om_forecast", return_value={"days": sun}) as fetch,
            ):
                result = await self.plugin.weather.query("current", city)
                self.assertEqual(fetch.await_args.args[1], expected_days)
                day = (result.get("days") or [result["today"]])[0]
                self.assertEqual(day["sun"], expected_sun)
                if expected_days == 2 and "today" in result:
                    self.assertEqual(result["today"]["sun"], "已有")

    async def test_sun_supplement_failures_keep_china_weather(self):
        async def stalled(*_):
            await asyncio.Event().wait()

        city = cn_location("杭州", "浙江")
        for name, region, side_effect in (
            ("failure", "浙江", RuntimeError("unavailable")),
            ("timeout", "浙江", stalled),
            ("other region", "广东", None),
        ):
            with (
                self.subTest(name=name),
                patch.object(weather, "QUERY_TIMEOUT", 0.06),
                patch.object(providers, "_aget_bytes", return_value=cn_index(current={"temp": "21"})),
                patch.object(providers.Providers, "_om_lookup", return_value=[om_location("杭州", region)]),
                patch.object(providers.Providers, "_om_forecast", side_effect=side_effect) as fetch,
            ):
                data = await self.plugin.weather.query("current", city)
                result = weather.format_result("current", data)
                self.assertIn("温度：21°C", result)
                self.assertIn("数据来源：中国天气网", result)
                self.assertNotIn("日出", result)
                self.assertEqual(fetch.await_count, int(side_effect is not None))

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
                "sunrise": [f"{day}T07:00" for day in dates],
                "sunset": [f"{day}T17:00" for day in dates],
            },
        }
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[]),
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("伦敦")]),
            patch.object(providers, "_aget_json", return_value=response) as request,
        ):
            answer = await self.plugin.get_weather(self.user_a, city="伦敦", view="daily", days=10)
        self.assertEqual(request.await_args.args[1]["forecast_days"], 10)
        self.assertEqual(request.await_count, 1)
        self.assertEqual(sum("12～21°C" in line for line in answer.splitlines()), 10)
        self.assertEqual(answer.count("日出 07:00 · 日落 17:00"), 10)

    async def test_open_meteo_missing_sun_does_not_repeat_forecast_request(self):
        response = {"daily": {"time": ["2024-04-08", "2024-04-09", "2024-04-10"]}}
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[]),
            patch.object(providers, "_aget_json", return_value=response) as request,
        ):
            data = await self.plugin.weather.query("daily", om_location("伦敦"), days=3)
        request.assert_awaited_once()
        self.assertEqual(data["source"], "Open-Meteo")
        self.assertTrue(all(not day.get("sun") for day in data["days"]))

    async def test_open_meteo_renders_uv_and_offline_moon_in_daily_and_current(self):
        dates = ["2024-04-08", "2024-04-09", "2024-04-10"]
        response = {
            "timezone": "UTC",
            "current": {"temperature_2m": 20},
            "daily": {
                "time": dates,
                "sunrise": [f"{day}T06:00" for day in dates],
                "uv_index_max": [0, 5.25, None],
            },
        }
        for kind in ("daily", "current"):
            with (
                self.subTest(kind=kind),
                patch.object(providers.Providers, "_cn_lookup", return_value=[]),
                patch.object(providers, "_aget_json", return_value=response) as request,
            ):
                data = await self.plugin.weather.query(kind, om_location("伦敦"), days=3)
                entries = [data["today"], *data["days"]] if kind == "current" else data["days"]
                self.assertEqual([day["uv"] for day in entries], ["紫外线 0", "紫外线 5.2", ""])
                output = weather.format_result(kind, data)
                self.assertIn("紫外线 0，新月", output)
                self.assertIn("紫外线 5.2，新月", output)
                self.assertEqual(output.count("紫外线"), 2)
                self.assertEqual(request.await_count, 1)
                self.assertIn("uv_index_max", request.await_args.args[1]["daily"].split(","))

    async def test_open_meteo_uses_us_aqi_without_chinese_category_or_local_advice(self):
        response = {"current": {"time": "2026-12-10T04:00", "us_aqi": 170, "pm2_5": 12}}
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[]),
            patch.object(providers.Providers, "_om_lookup", return_value=[om_location("伦敦")]),
            patch.object(providers, "_aget_json", return_value=response),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="伦敦", view="air")
        self.assertIn("US", answer)
        self.assertIn("170", answer)
        self.assertIn("PM2.5", answer)
        self.assertNotIn("中度污染", answer)
        self.assertNotIn("健康建议", answer)

    async def test_hourly_names_date_and_timezone_on_first_line(self):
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
            answer = await self.plugin.get_weather(self.user_a, city="上海", view="hourly")
        self.assertEqual(request.await_args.args[1]["forecast_hours"], 24)
        self.assertIn("2026-12-10", answer.splitlines()[0])
        self.assertIn("Asia/Shanghai", answer.splitlines()[0])
        self.assertIn("23:00", answer)
        self.assertIn("00:00", answer)

    async def test_english_candidate_region_can_be_passed_back_to_the_tool(self):
        regions = {
            "Missouri": {"name": "Springfield", "latitude": 37.21, "longitude": -93.29},
            "Illinois": {"name": "Springfield", "latitude": 39.8, "longitude": -89.64},
        }

        async def respond(url, params):
            if url == providers.OM_GEO_URL:
                self.assertEqual(params["name"], "Springfield")
                return {"results": [
                    {**loc, "country": "United States", "admin1": state}
                    for state, loc in regions.items()
                ]}
            self.assertEqual(params["latitude"], 39.8)
            return {"current": {"temperature_2m": 19}}

        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[]),
            patch.object(providers, "_aget_json", side_effect=respond),
        ):
            choices = await self.plugin.get_weather(self.user_a, city="Springfield")
            self.assertIn("城市名：Springfield，所属地区：United States / Illinois", choices)
            saved = await self.plugin.set_user_city(
                self.user_a, city="Springfield", region="United States / Illinois",
            )
            self.assertIn("已将你的默认天气城市设为United States Illinois Springfield", saved)
            for city, region in (("", ""), ("Springfield", "United States Illinois")):
                answer = await self.plugin.get_weather(self.user_a, city=city, region=region)
                self.assertIn("United States Illinois Springfield", answer)

    async def test_confirmed_district_matches_area_from_another_provider(self):
        right = {**om_location("市中区", "山东"), "admin2": "济南市"}
        wrong = {**right, "admin2": "枣庄市"}
        cn = cn_location("市中区", "山东省济南市")
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn]) as search,
            patch.object(providers.Providers, "_om_lookup", return_value=[wrong, right]),
            patch.object(providers, "_aget_bytes", return_value=cn_index()),
            patch.object(providers, "_aget_json", return_value={"current": {"temperature_2m": 0}}),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="市中区", region="山东省 / 济南市")
        search.assert_awaited_once_with("市中区")
        self.assertIn("温度：0°C", answer)
        self.assertIn("Open-Meteo", answer)

    async def test_cn_search_skips_bad_rows_and_distinguishes_malformed_response(self):
        station = {"ref": "101010300~chaoyang~朝阳区~Chaoyang~~~~~~北京市"}
        with patch.object(providers, "_aget_bytes", return_value=(
            f"({json.dumps([station, None, {'ref': 42}, {'ref': 'broken'}, station])})".encode()
        )):
            found = await self.plugin.weather.providers._cn_lookup("朝阳区")
        self.assertEqual([loc["name"] for loc in found], ["朝阳区"])
        with patch.object(providers.Providers, "_om_lookup", return_value=[]):
            for text, expected in ((b'([])', "城市名称"), (b'(<html>)', "定位服务暂时不可用"),
                                   (b'([broken])', "定位服务暂时不可用")):
                with self.subTest(text=text), patch.object(providers, "_aget_bytes", return_value=text):
                    self.assertIn(expected, await self.plugin.get_weather(self.user_a, city="北京"))
                    self.assertIn(expected, await self.plugin.set_user_city(self.user_a, city="北京"))

    async def test_warnings_merge_with_correct_attribution_when_qweather_has_no_live_data(self):
        plugin = main.WeatherPlugin(object(), {
            "qweather_api_key": "test-key", "qweather_api_host": "test.invalid",
        })

        async def qweather(path, *_):
            if "/weatheralert/" in path:
                return {"alerts": [{"headline": "大风蓝色预警"}, {"headline": "暴雨黄色预警"}]}
            if "/current/" in path:
                return {"condition": {"text": "--"}, "temperature": "--", "validTime": "0"}
            return {"days": []}

        location = om_location("北京", "北京市")
        alarms = ({"title": "大风蓝色预警"}, {"title": "雷电黄色预警"})
        with (
            patch.object(providers.Providers, "_qw_lookup", return_value=[location]),
            patch.object(providers.Providers, "_qw_get", side_effect=qweather),
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("北京", "北京")]),
            patch.object(providers, "_aget_bytes", return_value=cn_index(
                current={"temp": "0", "weather": "--"}, alerts=alarms,
            )),
        ):
            answer = await plugin.get_weather(self.user_a, city="北京")
        self.assertEqual(answer.count("大风蓝色预警"), 1)
        self.assertIn("大风蓝色预警（来源：和风天气、中国天气网）", answer)
        self.assertIn("暴雨黄色预警（来源：和风天气）", answer)
        self.assertIn("雷电黄色预警（来源：中国天气网）", answer)
        self.assertIn("温度：0°C", answer)
        self.assertNotIn("--", answer)

    async def test_alarms_only_are_displayed_when_all_live_and_forecast_data_are_missing(self):
        with (
            patch.object(providers.Providers, "_cn_lookup", return_value=[cn_location("北京", "北京")]),
            patch.object(providers.Providers, "_om_lookup", return_value=[]),
            patch.object(providers, "_aget_bytes", return_value=cn_index(
                current={"temp": "--", "weather": "  ", "WD": "--", "WS": "--"},
                alerts=({"title": "雷电黄色预警"},), forecast=False,
            )),
        ):
            answer = await self.plugin.get_weather(self.user_a, city="北京")
        self.assertIn("仅有气象预警", answer)
        self.assertIn("雷电黄色预警（来源：中国天气网）", answer)

    async def test_qweather_air_picks_first_standard_with_displayable_value(self):
        plugin = main.WeatherPlugin(object(), {
            "qweather_api_key": "test-key", "qweather_api_host": "test.invalid",
        })
        air = {"indexes": [
            {"code": "qaqi", "aqiDisplay": "21"},
            {"code": "cn-mee", "aqiDisplay": "--", "aqi": ""},
            {"code": "us-epa", "aqiDisplay": " ", "aqi": 0},
        ]}
        with (
            patch.object(providers.Providers, "_qw_lookup", return_value=[om_location("北京")]),
            patch.object(providers.Providers, "_qw_get", return_value=air),
        ):
            answer = await plugin.get_weather(self.user_a, city="北京", view="air")
        self.assertIn("AQI 0（us-epa）", answer)

    async def test_fallback_providers_share_one_deadline(self):
        plugin = main.WeatherPlugin(object(), {
            "qweather_api_key": "test-key", "qweather_api_host": "test.invalid",
        })

        async def second(_):
            await asyncio.Event().wait()

        with (
            patch.object(weather, "QUERY_TIMEOUT", 0.06),
            patch.object(asyncio, "timeout_at", wraps=asyncio.timeout_at) as timeout,
            patch.object(providers.Providers, "_qw_lookup", return_value=[]) as first_lookup,
            patch.object(providers.Providers, "_cn_lookup", side_effect=second) as second_lookup,
            patch.object(providers.Providers, "_om_lookup") as third_lookup,
        ):
            answer = await plugin.get_weather(self.user_a, city="北京")
        first_lookup.assert_awaited_once_with("北京")
        second_lookup.assert_awaited_once_with("北京")
        self.assertEqual(timeout.call_count, 2)
        self.assertEqual(timeout.call_args_list[0], timeout.call_args_list[1])
        third_lookup.assert_not_awaited()
        self.assertIn("定位服务暂时不可用", answer)

    async def test_qweather_add_on_timeouts_keep_main_weather_and_completed_alerts(self):
        plugin = main.WeatherPlugin(object(), {
            "qweather_api_key": "test-key", "qweather_api_host": "test.invalid",
        })

        async def respond(path, *_):
            if "/weather/v1/current/" in path:
                return {"temperature": {"value": 19}}
            if "/weatheralert/" in path:
                return {"alerts": [{"headline": "暴雨黄色预警"}]}
            if "/weather/v1/hourly/" in path:
                return {"hours": [{"forecastTime": "2026-12-10T12:00", "temperature": {"value": 19}}]}
            await asyncio.Event().wait()

        with (
            patch.object(weather, "QUERY_TIMEOUT", 0.06),
            patch.object(providers.Providers, "_qw_lookup", return_value=[om_location("北京")]),
            patch.object(providers.Providers, "_qw_get", side_effect=respond),
        ):
            current = await plugin.get_weather(self.user_a, city="北京")
            hourly = await plugin.get_weather(self.user_a, city="北京", view="hourly")
        self.assertIn("温度：19°C", current)
        self.assertIn("暴雨黄色预警（来源：和风天气）", current)
        self.assertIn("12:00 19°C", hourly)
        self.assertNotIn("未来2小时", hourly)

    async def test_days_infers_daily_and_rejects_view_conflict(self):
        with patch.object(
            self.plugin.weather,
            "query",
            return_value={
                "place": "北京",
                "days": [{"label": "今天", "text": "晴", "low": 2, "high": 12}],
                "source": "Open-Meteo",
            },
        ) as query:
            inferred = await self.plugin.get_weather(self.user_a, city="北京", days=5)
            default_daily = await self.plugin.get_weather(self.user_a, city="北京", view="daily")
            conflict = await self.plugin.get_weather(self.user_a, city="北京", view="hourly", days=5)
            conflict_current = await self.plugin.get_weather(self.user_a, city="北京", view="current", days=5)

        self.assertIn("日预报", inferred)
        self.assertIn("日预报", default_daily)
        self.assertEqual(query.await_count, 2)
        self.assertEqual(query.await_args_list[0].args[:3], ("daily", "北京", 5))
        self.assertEqual(query.await_args_list[1].args[:3], ("daily", "北京", 7))
        self.assertIn("days 参数仅适用于 daily", conflict)
        self.assertIn("days 参数仅适用于 daily", conflict_current)
