"""城市定位、数据源调度与天气结果文本。"""

import asyncio
import logging
import re
from dataclasses import dataclass
from itertools import combinations

from .providers import Providers, _iso_dt

logger = logging.getLogger(__name__)

CityInput = str | dict


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    timeout: float
    lookup: str
    fetchers: dict[str, str]


SOURCES = (
    Source("qw", "和风天气", 30, "_qw_lookup", {
        "current": "_qw_realtime", "daily": "_qw_forecast",
        "hourly_rain": "_qw_rain", "air": "_qw_air",
    }),
    Source("cn", "中国天气网", 26, "_cn_lookup", {
        "current": "_cn_realtime", "daily": "_cn_forecast", "air": "_cn_air",
    }),
    Source("om", "Open-Meteo", 24, "_om_lookup", {
        "current": "_om_realtime", "daily": "_om_forecast",
        "hourly_rain": "_om_rain", "air": "_om_air",
    }),
)

_SEPARATORS = re.compile(r"[\s,，、·/（）()]+")
_ADMIN_BOUNDARY = re.compile(r"(?<=[省市])(?<![省市][省市])(?=[\u4e00-\u9fff])")
_CHINA_REGIONS = (
    "内蒙古", "黑龙江", "北京", "天津", "上海", "重庆", "河北", "山西", "辽宁", "吉林",
    "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南", "广东",
    "广西", "海南", "四川", "贵州", "云南", "西藏", "陕西", "甘肃", "青海", "宁夏",
    "新疆", "台湾", "香港", "澳门",
)
_REGION_ALIASES = {
    "内蒙古自治区": "内蒙古", "广西壮族自治区": "广西", "西藏自治区": "西藏",
    "宁夏回族自治区": "宁夏", "新疆维吾尔自治区": "新疆",
    "香港特别行政区": "香港", "澳门特别行政区": "澳门",
}
_QUALIFIED_PREFIXES = tuple(
    sorted(
        (*_CHINA_REGIONS, *_REGION_ALIASES),
        key=len, reverse=True,
    )
)


def _compact(place: str) -> str:
    return re.sub(r"[\W_]+", "", place.casefold())


def _place_key(place: str) -> str:
    text = _compact(place)
    return _REGION_ALIASES.get(text) or re.sub(r"[省市区县]$", "", text)


def _region_parts(region: str) -> list[str]:
    return [part for field in _SEPARATORS.split(region) if field
            for part in _ADMIN_BOUNDARY.split(field) if part]


def _location_scope(location: dict) -> tuple[str, ...]:
    # 由外到内。中国天气网部分站点只在 region 中给出省市。
    fields = [location.get(key) or "" for key in ("country", "admin1", "admin2", "admin3", "admin4")]
    region = _region_parts(location.get("region") or "")
    if region and _place_key(region[0]) not in _CHINA_REGIONS:
        for prefix in _QUALIFIED_PREFIXES:
            if region[0].startswith(prefix) and len(region[0]) > len(prefix):
                region[:1] = [prefix, region[0][len(prefix):]]
                break
    fields.extend(region)
    if not any(fields):
        name = _place_key(location["name"])
        fields = [part for part in _region_parts(location.get("display") or "")
                  if _place_key(part) != name]
    name = _place_key(location["name"])
    unique = {}
    for field in fields:
        key = _place_key(field)
        if key and key != name:
            unique.setdefault(key, field)
    return tuple(unique.values())


def _scope_pattern(region: str) -> str:
    key = _place_key(region)
    raw = _compact(region)
    short = re.escape(key)
    if re.search(r"[\u4e00-\u9fff]", key):
        short += r"[省市区县]?"
    full = [short]
    full.extend(re.escape(alias) for alias, short in _REGION_ALIASES.items() if short == key)
    if raw != key and raw not in _REGION_ALIASES:
        full.append(re.escape(raw))
    return f"(?:{'|'.join(full)})"


def _matching_places(query: str, candidates: list[dict]) -> list[dict]:
    compact = _compact(query)
    full_key = _place_key(query)
    matches = []
    for location in candidates:
        names = tuple(name for name in (location["name"], *location.get("aliases", [])) if name)
        if any(full_key == _place_key(name) for name in names):
            matches.append(location)
            continue
        scope = _location_scope(location)
        # 支持省市在前，或候选显示名中的地名在前。所给限定必须逐段吻合。
        for path in (path for size in range(1, len(scope) + 1) for path in combinations(scope, size)):
            if any(re.fullmatch("".join(map(_scope_pattern, form)), compact) for name in names
                   for form in ((*path, name), (name, *reversed(path)))):
                matches.append(location)
                break
    return matches


def _lookup_locality(query: str) -> str:
    explicit = [part for part in _SEPARATORS.split(query) if part]
    if len(explicit) > 1:
        # 候选显示名以括号或中点补充省市，普通输入则通常先写省市。
        if "（" in query or "(" in query or "·" in query:
            return explicit[0]
        if re.search(r"[\u4e00-\u9fff,，、/]", query):
            return explicit[-1]
        return ""
    parts = _ADMIN_BOUNDARY.split(query)
    if len(parts) > 1 and len(parts[0]) > 1:
        return parts[-1]
    for prefix in _QUALIFIED_PREFIXES:
        if _place_key(query) == _place_key(prefix):
            return ""
        if query.startswith(prefix) and len(query) > len(prefix):
            rest = query[len(prefix):]
            return rest
    return ""


def _same_region(bound: dict, candidate: dict) -> bool:
    for key in ("country", "admin1", "admin2", "admin3", "admin4"):
        left, right = bound.get(key), candidate.get(key)
        if left and right and _place_key(left) != _place_key(right):
            return False
    bound_scope = tuple(map(_place_key, _location_scope(bound)))
    candidate_scope = tuple(map(_place_key, _location_scope(candidate)))
    if not bound_scope:
        return True
    if any(region not in candidate_scope for region in bound_scope if region in _CHINA_REGIONS):
        return False
    # Some providers omit intermediate regions. Verify the closest named region.
    return bound_scope[-1] in candidate_scope or (
        candidate_scope and candidate_scope[-1] in bound_scope
        and not any(region not in bound_scope for region in candidate_scope if region in _CHINA_REGIONS)
    )


class WeatherService:
    def __init__(self, qweather_key: str, qweather_host: str):
        self.providers = Providers(qweather_key, qweather_host)
        self.sources = SOURCES if qweather_key and qweather_host else SOURCES[1:]

    async def _lookup(self, source: Source, city: str) -> list[dict]:
        lookup = getattr(self.providers, source.lookup)
        candidates = await lookup(city)
        matches = _matching_places(city, candidates)
        if not matches:
            locality = _lookup_locality(city)
            if locality and locality != city:
                matches = _matching_places(city, await lookup(_place_key(locality) or locality))
        return matches

    async def find_city(self, city: str) -> list[dict]:
        lookup_succeeded = False
        for source in self.sources:
            try:
                async with asyncio.timeout(source.timeout):
                    candidates = await self._lookup(source, city)
                lookup_succeeded = True
                if candidates:
                    return candidates
            except Exception as exc:
                logger.debug("天气插件 %s 定位失败（%s）", source.name, type(exc).__name__)
        if not lookup_succeeded:
            raise WeatherUnavailable("天气定位服务暂时不可用，请稍后重试。")
        return []

    async def _source_location(self, source: Source, city: CityInput) -> dict | None:
        if isinstance(city, str):
            candidates = await self._lookup(source, city)
            return candidates[0] if candidates else None
        if source.key == "cn" and city.get("station_id"):
            return city
        if source.key != "cn" and city.get("lat") is not None and city.get("lon") is not None:
            return city
        candidates = await self._lookup(source, city["name"])
        candidates = [loc for loc in candidates if _same_region(city, loc)]
        return candidates[0] if len(candidates) == 1 else None

    async def query(self, kind: str, city: CityInput, days: int = 7) -> dict:
        partial = None
        fallback_alarms = []
        attempted = []
        target = city
        for source in self.sources:
            method = source.fetchers.get(kind)
            if method is None:
                continue
            attempted.append(source.name)
            try:
                async with asyncio.timeout(source.timeout):
                    location = await self._source_location(source, target)
                    if location is None:
                        continue
                    if isinstance(target, str):
                        target = location
                    fetch = getattr(self.providers, method)
                    data = await fetch(location, days) if kind == "daily" else await fetch(location)
            except Exception as exc:
                logger.debug("天气插件 %s 获取 %s 失败（%s）", source.name, kind, type(exc).__name__)
                continue
            if not data:
                continue
            if kind == "daily" and len(data["days"]) < days:
                if partial is None or len(data["days"]) > len(partial["days"]):
                    partial = data
            elif kind == "current" and data.get("has_realtime") is False:
                for alarm in data.get("alarms") or []:
                    if alarm not in fallback_alarms:
                        fallback_alarms.append(alarm)
                if partial is None and (data.get("today") or data.get("days")):
                    partial = data
            else:
                break
        else:
            if not partial:
                raise WeatherUnavailable(f"暂时查不到数据（已尝试{'、'.join(attempted)}）。请确认城市名称或稍后重试。")
            data = partial
            if kind == "daily":
                data = {**partial, "forecast_note": f"请求 {days} 天，该数据源目前提供 {len(partial['days'])} 天。"}
        if fallback_alarms and not data.get("alarms"):
            data = {**data, "alarms": fallback_alarms}
        return data


class WeatherUnavailable(Exception):
    pass


def _place(data: dict) -> str:
    return data.get("place") or data.get("city") or ""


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
    if day.get("sun"):
        fields.append(day["sun"])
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
    title = "仅有日预报" if data.get("has_realtime") is False else "实时天气"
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
        lines.append(f"预警：{warning['title']}")
        expire = warning.get("expire") or warning.get("expire_time")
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


def _rain_text(data: dict) -> list[str]:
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
    "hourly_rain": _rain_text,
    "air": _air_text,
}


def format_result(kind: str, data: dict) -> str:
    return "\n".join([*_FORMATTERS[kind](data), f"数据来源：{data['source']}"])
