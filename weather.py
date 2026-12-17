"""城市定位、数据源调度与天气结果文本。"""

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .providers import Providers, _iso_dt, _md_of

logger = logging.getLogger(__name__)

CityInput = str | dict


QUERY_TIMEOUT = 30
_AREA_SEPARATOR = re.compile(r"\s*(?:[,，、/·])\s*")
_ADMIN_SEPARATOR = re.compile(r"(?<=[省市])(?<![省市][省市])(?=[\u4e00-\u9fff])")
_LOCALITY_SUFFIXES = ("市", "区", "县")

_CHINA_REGIONS = {
    "内蒙古", "黑龙江", "北京", "天津", "上海", "重庆", "河北", "山西", "辽宁", "吉林",
    "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南", "广东",
    "广西", "海南", "四川", "贵州", "云南", "西藏", "陕西", "甘肃", "青海", "宁夏",
    "新疆", "台湾", "香港", "澳门",
}
_MUNICIPALITIES = ("北京", "天津", "上海", "重庆")
_REGION_ALIASES = {
    "内蒙古自治区": "内蒙古", "广西壮族自治区": "广西", "西藏自治区": "西藏",
    "宁夏回族自治区": "宁夏", "新疆维吾尔自治区": "新疆",
    "香港特别行政区": "香港", "澳门特别行政区": "澳门",
}
_NEW_MOON_EPOCH = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
_SYNODIC_MONTH = 29.53058867
_MOON_PHASES = ("新月", "蛾眉月", "上弦月", "盈凸月", "满月", "亏凸月", "下弦月", "残月")


class WeatherUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    lookup: Callable
    fetchers: dict[str, Callable]
    deadline_fetchers: frozenset[str] = frozenset()

    async def fetch(self, kind: str, location: dict, days: int, deadline: float) -> dict:
        fetcher = self.fetchers[kind]
        if kind in self.deadline_fetchers:
            # These fetchers time out their requests individually to keep completed data.
            return await fetcher(location, deadline=deadline)
        async with asyncio.timeout_at(deadline):
            return await fetcher(location, days) if kind == "daily" else await fetcher(location)


def _place_key(place: str) -> str:
    text = " ".join(place.casefold().split())
    if text == "china":
        return "中国"
    return _REGION_ALIASES.get(text) or re.sub(r"[省市区县]$", "", text)


def _area_parts(region: str) -> list[str]:
    return [part.strip() for field in _AREA_SEPARATOR.split(region)
            for part in _ADMIN_SEPARATOR.split(field) if part.strip()]


def _areas(location: dict) -> dict[str, str]:
    fields = [location.get(key) or "" for key in ("country", "admin1", "admin2", "admin3", "admin4")]
    fields.extend(_area_parts(location.get("region") or ""))
    result = {}
    for field in fields:
        key = _place_key(field)
        if key:
            result.setdefault(key, field)
    return result


def _city_and_region(city: str, region: str) -> tuple[str, str]:
    if region:
        return city, region
    # Accept older qualified Chinese inputs as well as separate tool arguments.
    if match := re.fullmatch(r"(.+?)\s*[（(](.+)[）)]", city):
        return match[1], match[2]
    if not city or city[0].isascii():
        return city, ""
    explicit, separator, rest = city.partition("省")
    if separator and explicit in _CHINA_REGIONS and rest:
        city, region = rest.lstrip(), f"{explicit}省"
    else:
        for prefix in (*_REGION_ALIASES, *_MUNICIPALITIES):
            if city.startswith(prefix) and _place_key(city) != _place_key(prefix):
                tail = city[len(prefix):]
                locality = tail.removeprefix("市").lstrip()
                if len(locality) > 1:
                    city = locality
                    region = f"{prefix}市" if prefix in _MUNICIPALITIES and tail.startswith("市") else prefix
                    break
    area, sep, locality = city.partition("市")
    if sep and area and locality and locality.endswith(("区", "县")):
        return locality, " / ".join(filter(None, (region, f"{area}市")))
    return city, region


def _matches_region(region: str, location: dict) -> bool:
    areas = _areas(location)
    requested = _area_parts(region)
    region_parts = _area_parts(location.get("region") or "")
    for part in requested:
        suffix = part[-1]
        if suffix not in ("省", "市"):
            continue
        name = _place_key(part)
        # Direct-administered municipalities may be listed in admin1.
        admin = "admin1" if suffix == "省" or name in _MUNICIPALITIES else "admin2"
        value = location.get(admin)
        if value and _place_key(value) != name:
            return False
        labeled = {_place_key(area) for area in region_parts if area.endswith(suffix)}
        if labeled and name not in labeled:
            return False
    # If the provider omits a level, use the available place names.
    area_keys = set(areas)
    if area_keys.intersection(_CHINA_REGIONS):
        area_keys.add("中国")
    if requested and all(_place_key(part) in area_keys for part in requested):
        return True
    # English regions can contain spaces within a single administrative name.
    parts = tuple(areas)
    return any(_place_key(region) == " ".join(parts[:i]) for i in range(2, len(parts) + 1))


def _same_region(bound: dict, candidate: dict) -> bool:
    for key in ("country", "admin1", "admin2", "admin3", "admin4"):
        left, right = bound.get(key), candidate.get(key)
        if left and right and _place_key(left) != _place_key(right):
            return False
    bound_areas, candidate_areas = _areas(bound), _areas(candidate)
    for location, areas in ((bound, bound_areas), (candidate, candidate_areas)):
        name = _place_key(location["name"])
        if name not in _CHINA_REGIONS:
            areas.pop(name, None)
    if not bound_areas:
        return True
    bound_provinces = bound_areas.keys() & _CHINA_REGIONS
    candidate_provinces = candidate_areas.keys() & _CHINA_REGIONS
    if bound_provinces and bound_provinces != candidate_provinces:
        return False
    # Providers can omit intermediate regions. Check the closest available one.
    return bool(candidate_areas) and (
        next(reversed(bound_areas)) in candidate_areas or next(reversed(candidate_areas)) in bound_areas
    )


def _city_not_found(city: str) -> WeatherUnavailable:
    return WeatherUnavailable(f"暂时无法定位“{city}”，请确认城市名称或补充省市后重试。")


def _confirmed_city(city: str, candidates: list[dict]) -> dict:
    if len(candidates) > 1:
        lines = []
        for loc in candidates[:8]:
            region = " / ".join(_areas(loc).values())
            lines.append(f"- 城市名：{loc['name']}，所属地区：{region or '未提供'}")
        raise WeatherUnavailable(
            f"“{city}”有多个候选城市，请向用户确认所属地区后，用城市名和所属地区分别填写 city 和 region。\n"
            + "\n".join(lines)
        )
    return candidates[0]


def _moon_phase_name(target_date: date, zone: tzinfo | None = None) -> str:
    noon = datetime.combine(target_date, time(12), tzinfo=zone).astimezone(timezone.utc)
    elapsed_days = (noon - _NEW_MOON_EPOCH).total_seconds() / 86400
    cycle = (elapsed_days % _SYNODIC_MONTH) / _SYNODIC_MONTH
    return _MOON_PHASES[int(cycle * len(_MOON_PHASES) + 0.5) % len(_MOON_PHASES)]


def _moon_day_date(day: dict, expected: date) -> date:
    if full_date := _iso_dt(day.get("iso_date")) or _iso_dt(day.get("date")):
        return full_date.date()
    if match := re.fullmatch(r"(\d{1,2})[/-](\d{1,2})", day.get("date") or ""):
        month, day_of_month = map(int, match.groups())
        candidates = []
        for year in (expected.year - 1, expected.year, expected.year + 1):
            try:
                candidates.append(date(year, month, day_of_month))
            except ValueError:
                continue
        if candidates:
            return min(candidates, key=lambda candidate: abs(candidate - expected))
    return expected


def _supplement_moon(entries: list, data: dict, target: dict) -> None:
    zone = timezone(timedelta(hours=8)) if data.get("source") == "中国天气网" else None
    if zone is None and (zone_name := data.get("timezone") or target.get("timezone")):
        try:
            zone = ZoneInfo(zone_name)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    today = datetime.now(zone).date()
    for i, day in enumerate(entries):
        if day and not day.get("moon_phase"):
            target_date = _moon_day_date(day, today + timedelta(days=i))
            day["moon_phase"] = _moon_phase_name(target_date, zone)


class WeatherService:
    def __init__(self, qweather_key: str, qweather_host: str):
        self.providers = Providers(qweather_key, qweather_host)

    @property
    def sources(self) -> tuple[Source, ...]:
        p = self.providers
        sources = (
            Source("qw", "和风天气", p._qw_lookup, {
                "current": p._qw_realtime, "daily": p._qw_forecast,
                "hourly": p._qw_hourly, "air": p._qw_air,
            }, deadline_fetchers=frozenset({"current", "hourly"})),
            Source("cn", "中国天气网", p._cn_lookup, {
                "current": p._cn_realtime, "daily": p._cn_forecast, "air": p._cn_air,
            }),
            Source("om", "Open-Meteo", p._om_lookup, {
                "current": p._om_realtime, "daily": p._om_forecast,
                "hourly": p._om_hourly, "air": p._om_air,
            }),
        )
        return sources if p.qweather_key and p.qweather_host else sources[1:]

    async def _lookup(self, source: Source, city: str, region: str = "") -> list[dict]:
        name = _place_key(city)
        candidates = await source.lookup(city)
        matches = [
            loc for loc in candidates
            if any(_place_key(alias) == name for alias in (loc["name"], *loc.get("aliases", [])))
            and (not region or _matches_region(region, loc))
        ]
        if city.endswith(_LOCALITY_SUFFIXES):
            exact = [loc for loc in matches if loc["name"] == city]
            return exact or [loc for loc in matches if not loc["name"].endswith(_LOCALITY_SUFFIXES)]
        return matches

    async def find_city(self, city: str, region: str = "") -> dict:
        name, region = _city_and_region(city, region)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + QUERY_TIMEOUT
        failed = False
        for source in self.sources:
            if loop.time() >= deadline:
                failed = True
                break
            try:
                async with asyncio.timeout_at(deadline):
                    candidates = await self._lookup(source, name, region)
            except Exception as exc:
                failed = True
                logger.debug("天气插件 %s 定位失败（%s）", source.name, type(exc).__name__)
                continue
            if candidates:
                return _confirmed_city(city, candidates)
        if failed:
            raise WeatherUnavailable("天气定位服务暂时不可用，请稍后重试。")
        raise _city_not_found(city)

    async def _source_location(self, source: Source, city: dict, region: str) -> dict | None:
        if source.key == "cn" and city.get("station_id"):
            return city
        if source.key != "cn" and city.get("lat") is not None and city.get("lon") is not None:
            return city
        candidates = [loc for loc in await self._lookup(source, city["name"], region) if _same_region(city, loc)]
        return candidates[0] if len(candidates) == 1 else None

    async def _supplement_sun(
        self, kind: str, data: dict, target: dict, region: str, deadline: float,
    ) -> None:
        if data.get("source") == "Open-Meteo":
            return
        days = data.get("days") or []
        # Current forecasts keep today's slot even if today's forecast is absent.
        entries = [data.get("today"), *days] if kind == "current" else days
        missing = [(i, day) for i, day in enumerate(entries) if day and not day.get("sun")]
        if not missing:
            return

        now = asyncio.get_running_loop().time()
        if now >= deadline:
            return
        try:
            async with asyncio.timeout_at(min(deadline, now + 4.0)):
                source = next(source for source in self.sources if source.key == "om")
                location = await self._source_location(source, target, region)
                if location is None:
                    return
                forecast = await source.fetchers["daily"](location, len(entries))
                sun_days = forecast.get("days") or []
                sun_by_date = {day["date"]: day["sun"] for day in sun_days if day.get("date") and day.get("sun")}
                for i, day in missing:
                    date = _md_of(day.get("date") or "").replace("-", "/")
                    if date:
                        sun = sun_by_date.get(date)
                    else:
                        sun = sun_days[i].get("sun") if i < len(sun_days) else None
                    if sun:
                        day["sun"] = sun
        except Exception as exc:
            logger.debug("天气插件补充日出日落失败（%s）", type(exc).__name__)

    async def query(self, kind: str, city: CityInput, days: int = 7, region: str = "") -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + QUERY_TIMEOUT
        target = city if isinstance(city, dict) else None
        if isinstance(city, str):
            name, region = _city_and_region(city, region)
        data = None
        partial = None
        alarms = {}
        lookup_failed = False
        attempted = []
        for source in self.sources:
            if kind not in source.fetchers:
                continue
            if loop.time() >= deadline:
                break
            attempted.append(source.name)
            try:
                async with asyncio.timeout_at(deadline):
                    if target is None:
                        candidates = await self._lookup(source, name, region)
                    else:
                        location = await self._source_location(source, target, region)
            except Exception as exc:
                lookup_failed = True
                logger.debug("天气插件 %s 定位失败（%s）", source.name, type(exc).__name__)
                continue
            if target is None:
                if not candidates:
                    continue
                location = target = _confirmed_city(str(city), candidates)
            if location is None:
                continue
            try:
                result = await source.fetch(kind, location, days, deadline)
            except Exception as exc:
                logger.debug("天气插件 %s 获取 %s 失败（%s）", source.name, kind, type(exc).__name__)
                continue
            if not result:
                continue
            if kind == "current":
                for alarm in result.get("alarms") or []:
                    key = tuple(alarm.get(field) or "" for field in ("title", "body", "expire", "defense"))
                    previous = alarms.get(key)
                    if previous is None:
                        details = {field: value for field, value in alarm.items() if field != "source"}
                        alarms[key] = {**details, "sources": [alarm["source"]]}
                    elif alarm["source"] not in previous["sources"]:
                        previous["sources"].append(alarm["source"])
                if result.get("has_realtime") is False:
                    if partial is None and (result.get("today") or result.get("days")):
                        partial = result
                    continue
            elif kind == "daily" and len(result["days"]) < days:
                if partial is None or len(result["days"]) > len(partial["days"]):
                    partial = result
                continue
            data = result
            break
        if not data:
            if partial:
                data = partial
                if kind == "daily":
                    data = {**partial, "forecast_note": f"请求 {days} 天，该数据源目前提供 {len(partial['days'])} 天。"}
            elif alarms:
                data = {"place": target.get("place") or target["name"], "has_realtime": False}
            elif target is None and (lookup_failed or loop.time() >= deadline):
                raise WeatherUnavailable("天气定位服务暂时不可用，请稍后重试。")
            elif target is None:
                raise _city_not_found(str(city))
            else:
                raise WeatherUnavailable(f"暂时查不到数据（已尝试{'、'.join(attempted)}），请稍后重试。")
        if target is not None and kind in ("current", "daily"):
            entries = data.get("days") or []
            if kind == "current":
                entries = [data.get("today"), *entries]
            _supplement_moon(entries, data, target)
            await self._supplement_sun(kind, data, target, region, deadline)
        return {**data, "alarms": list(alarms.values())} if alarms else data


def _place(data: dict) -> str:
    return data["place"]


def _time_text(data: dict) -> str:
    return " ".join(str(data[key]) for key in ("observed_at", "timezone") if data.get(key))


def _day_text(day: dict) -> str:
    label = " ".join(dict.fromkeys(str(day[key]) for key in ("label", "date", "weekday") if day.get(key)))
    fields = [day.get("text") or ""]
    low, high = day.get("low"), day.get("high")
    has_low = low not in (None, "", "?")
    has_high = high not in (None, "", "?")
    if has_low and has_high:
        fields.append(f"{low}～{high}°C")
    elif has_low:
        fields.append(f"最低 {low}°C")
    elif has_high:
        fields.append(f"最高 {high}°C")
    if day.get("pop"):
        fields.append(f"降水概率 {day['pop']}")
    fields.extend(day[key] for key in ("sun", "uv") if day.get(key))
    if moon := " · ".join(day[key] for key in ("moon_phase", "moon_times") if day.get(key)):
        fields.append(moon)
    detail = "，".join(field for field in fields if field)
    return f"{label}：{detail}" if detail else label


def _aqi_text(data: dict) -> str:
    details = "，".join(str(data[key]) for key in ("standard", "category") if data.get(key))
    value = f"AQI {data['value']}" if data.get("value") not in (None, "") else "AQI"
    return f"{value}（{details}）" if details else value


def _air_lines(data: dict) -> list[str]:
    return [f"{label}：{data[key]}" for key, label in (
        ("primary", "首要污染物"), ("pollutants", "污染物"), ("advice", "数据源指引"),
    ) if data.get(key)]


def _current_text(data: dict) -> list[str]:
    title = "实时天气"
    if data.get("has_realtime") is False:
        title = "仅有日预报" if data.get("today") or data.get("days") else "仅有气象预警"
    lines = [f"{_place(data)} · {title}"]
    if observed_at := _time_text(data):
        lines.append(f"观测时间：{observed_at}")
    for field, label, unit in (
        ("cond", "天气", ""), ("temp", "温度", "°C"), ("feels", "体感", "°C"),
        ("humidity", "湿度", ""), ("wind", "风", ""), ("pressure", "气压", " hPa"),
        ("vis", "能见度", " km"), ("precip", "降水量", " mm"),
    ):
        value = data.get(field)
        if value not in (None, ""):
            lines.append(f"{label}：{value}{unit}")
    if aqi := data.get("aqi"):
        lines.extend([_aqi_text(aqi), *_air_lines(aqi)])
    if today := data.get("today"):
        lines.append(_day_text(today))
    lines.extend(_day_text(day) for day in data.get("days") or [])
    if tips := data.get("tips"):
        lines.append(f"生活指数：{tips}")
    for warning in data.get("alarms") or []:
        sources = "、".join(warning.get("sources") or [warning["source"]])
        lines.append(f"预警：{warning['title']}（来源：{sources}）")
        expire = warning.get("expire")
        if expire:
            lines.append(f"失效时间：{expire}")
        if body := warning.get("body"):
            lines.append(body)
        if defense := warning.get("defense"):
            lines.append(f"防御指南：{defense}")
    return lines


def _daily_text(data: dict) -> list[str]:
    lines = [f"{_place(data)} · 日预报", *(_day_text(day) for day in data["days"])]
    if note := data.get("forecast_note"):
        lines.append(note)
    return lines


def _air_text(data: dict) -> list[str]:
    lines = [f"{_place(data)} · 空气质量", _aqi_text(data), *_air_lines(data)]
    if observed_at := _time_text(data):
        lines.append(f"观测时间：{observed_at}")
    return lines


def _hourly_text(data: dict) -> list[str]:
    entries = data["entries"]
    first = _iso_dt(entries[0]["time"])
    last = _iso_dt(entries[-1]["time"])
    dates = first.date().isoformat() if first else "日期未知"
    if first and last and first.date() != last.date():
        dates += f" 至 {last.date().isoformat()}"
    zone = data.get("timezone") or (first.strftime("UTC%z") if first and first.tzinfo else "时区未知")
    lines = [f"{_place(data)} · 未来 24 小时逐小时天气 · {dates}（{zone}）"]
    if summary := data.get("minutely_summary"):
        lines.append(f"未来2小时：{summary}")
    for entry in entries:
        stamp = _iso_dt(entry["time"])
        clock = stamp.strftime("%m-%d %H:%M") if stamp else entry["time"]
        fields = [clock]
        if entry.get("temp") not in (None, ""):
            fields.append(f"{entry['temp']}°C")
        if entry.get("text"):
            fields.append(entry["text"])
        if entry.get("pop"):
            fields.append(f"降水{entry['pop']}")
        if entry.get("mm") not in (None, ""):
            fields.append(f"{entry['mm']}mm")
        lines.append(" ".join(fields))
    return lines


_FORMATTERS = {
    "current": _current_text,
    "daily": _daily_text,
    "hourly": _hourly_text,
    "air": _air_text,
}


def format_result(kind: str, data: dict) -> str:
    lines = _FORMATTERS[kind](data)
    if source := data.get("source"):
        lines.append(f"数据来源：{source}")
    return "\n".join(lines)
