"""天气数据源适配、HTTP 请求与基础单位换算。"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from math import isfinite
from typing import Any


# Open-Meteo WMO 天气代码 -> 中文描述
WMO_CODES: dict[int, str] = {
    0: "晴",
    1: "基本晴朗",
    2: "局部多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "毛毛雨",
    53: "毛毛雨",
    55: "强毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "强阵雨",
    82: "暴阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷暴",
    96: "雷暴伴小冰雹",
    99: "雷暴伴大冰雹",
}

# 中国天气网天气代码（fa/fb 字段）-> 中文描述
CN_WEATHER_CODES: dict[str, str] = {
    "00": "晴",
    "01": "多云",
    "02": "阴",
    "03": "阵雨",
    "04": "雷阵雨",
    "05": "雷阵雨伴冰雹",
    "06": "雨夹雪",
    "07": "小雨",
    "08": "中雨",
    "09": "大雨",
    "10": "暴雨",
    "11": "大暴雨",
    "12": "特大暴雨",
    "13": "阵雪",
    "14": "小雪",
    "15": "中雪",
    "16": "大雪",
    "17": "暴雪",
    "18": "雾",
    "19": "冻雨",
    "20": "沙尘暴",
    "21": "小到中雨",
    "22": "中到大雨",
    "23": "大到暴雨",
    "24": "暴雨到大暴雨",
    "25": "大暴雨到特大暴雨",
    "26": "小到中雪",
    "27": "中到大雪",
    "28": "大到暴雪",
    "29": "浮尘",
    "30": "扬沙",
    "31": "强沙尘暴",
    "32": "飓风",
    "49": "强浓雾",
    "53": "霾",
    "54": "中度霾",
    "55": "重度霾",
    "56": "严重霾",
    "99": "无",
}

# 和风降水类型 -> 中文
QW_PRECIP_TYPES = {
    "rain": "雨",
    "snow": "雪",
    "ice": "冰粒",
    "mixed": "雨夹雪",
    "none": "无",
    "unknown": "未知",
}

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# Open-Meteo
OM_GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
OM_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OM_AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

# 中国天气网（零 Key、国内直连）。weather_index 一次返回实况/今日预报/预警/生活指数/多日预报
CN_SEARCH_URL = "http://toy1.weather.com.cn/search"
CN_INDEX_URL = "http://d1.weather.com.cn/weather_index/{}.html"
CN_REFERER = "http://www.weather.com.cn/"

UA = "Mozilla/5.0 (AstrBot-Weather-Plugin/2.3)"


def _http_get_bytes(
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = 8.0,
    referer: str | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    """同步 HTTP GET 返回原始字节（兼容 GBK 等非 UTF-8 响应）。

    和风天气新版 API Host 强制 Gzip 压缩，检测魔数并解压。
    """
    full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
    req_headers = {"User-Agent": UA}
    if referer:
        req_headers["Referer"] = referer
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(full_url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data


async def _aget_bytes(
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = 8.0,
    referer: str | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    """异步包装同步请求，不阻塞事件循环。"""
    return await asyncio.to_thread(_http_get_bytes, url, params, timeout, referer, headers)


def _decode(raw: bytes) -> str:
    """优先 UTF-8，失败回退 GBK（中国天气网历史响应为 GBK 编码）。"""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


async def _aget_json(
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = 8.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """GET 并解析 JSON（用于 Open-Meteo / 和风天气）。"""
    raw = await _aget_bytes(url, params, timeout, headers=headers)
    return json.loads(_decode(raw))


def _num(v: Any) -> str:
    """数值 -> 紧凑字符串（31.0 -> "31"，31.71 -> "31.7"）；无法解析返回空串。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return f"{f:.1f}".removesuffix(".0") if isfinite(f) else ""


def _pct(v: Any) -> str:
    """已是百分数值（0-100）-> 带百分号字符串。"""
    s = _num(v)
    return f"{s}%" if s else ""


def _pct_from_frac(v: Any) -> str:
    """将和风 v1 的 0–1 小数换算为百分比。"""
    try:
        return _pct(float(v) * 100)
    except (TypeError, ValueError):
        return ""


def _vis_km(vis: Any) -> str:
    """将和风 v1 的能见度换算为公里。"""
    if not isinstance(vis, dict):
        return ""
    v = vis.get("value")
    unit = str(vis.get("unit") or "").strip().lower()
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    if unit in ("m", "meter", "meters", "米"):
        f = f / 1000.0
    return _num(f)


def _iso_dt(s: Any) -> datetime | None:
    """解析 ISO 时间（兼容尾部 Z），失败返回 None。"""
    text = str(s or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _alarm_expired(value: Any, now: datetime) -> bool:
    expiry = _iso_dt(value)
    return expiry is not None and expiry.timestamp() <= now.timestamp()


def _alarm_time_text(s: Any) -> str:
    dt = _iso_dt(s)
    return dt.isoformat(sep=" ", timespec="minutes") if dt else str(s or "")


def _time_zone(value: Any) -> str:
    dt = _iso_dt(value)
    return (dt.tzname() or "") if dt else ""


def _extract_json_var(text: str, var: str) -> dict[str, Any]:
    """从 JS 变量赋值文本中提取 JSON 对象，如 `var dataSK = {...};`。"""
    m = re.search(rf"var\s+{re.escape(var)}\s*=\s*(?={{)", text)
    if not m:
        return {}
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, m.end())
    except json.JSONDecodeError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _aqi_category(aqi: Any, category: Any, standard: str) -> str:
    """保留原始等级，在明确使用中国标准时补全缺失等级。"""
    if category:
        return str(category)
    if standard.casefold() != "cn-mee" and "hj 633-2012" not in standard.casefold():
        return ""
    try:
        v = float(aqi)
    except (TypeError, ValueError):
        return ""
    if not isfinite(v) or v < 0:
        return ""
    if v <= 50:
        return "优"
    if v <= 100:
        return "良"
    if v <= 150:
        return "轻度污染"
    if v <= 200:
        return "中度污染"
    if v <= 300:
        return "重度污染"
    return "严重污染"


def _deg_to_dir(deg: Any) -> str:
    """风向角度 -> 八方位中文。"""
    try:
        d = float(deg)
    except (TypeError, ValueError):
        return ""
    names = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
    return names[int((d + 22.5) // 45) % 8] if isfinite(d) else ""


def _cn_code_text(code: Any) -> str:
    """中国天气网天气代码 -> 中文描述。"""
    if code is None or code == "":
        return ""
    return CN_WEATHER_CODES.get(str(code).zfill(2), "未知")


def _combine_day_night(day_text: str, night_text: str) -> str:
    if not night_text or day_text == night_text:
        return day_text or "未知"
    if not day_text:
        return night_text
    return f"{day_text}转{night_text}"


def _weekday_of(date_str: str) -> str:
    try:
        d = datetime.strptime(date_str[:10], "%Y-%m-%d")
        return WEEKDAYS[d.weekday()]
    except ValueError:
        return ""


def _md_of(date_str: str) -> str:
    s = (date_str or "")[:10]
    return s[5:].replace("-", "/") if len(s) >= 10 else s


def _hm_of(iso_time: str) -> str:
    """ISO 时间（本地时）-> "HH:MM"。"""
    s = iso_time or ""
    if "T" in s and len(s) >= 16:
        return s[11:16]
    return ""


def _beaufort(kmh: float) -> int:
    """风速 km/h -> 蒲福风级（近似）。bounds 为各级下界，故命中时级数为 i-1。"""
    bounds = (1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 117)
    for i, b in enumerate(bounds, 1):
        if kmh < b:
            return i - 1
    return 12


class Providers:
    """将各站点的响应转换为插件使用的天气字段。"""

    def __init__(self, qweather_key: str, qweather_host: str):
        self.qweather_key = qweather_key
        self.qweather_host = qweather_host

    async def _qw_get(self, path: str, params: dict[str, Any] | None = None, timeout: float = 6.0):
        """和风 v1 请求：X-QW-Api-Key 请求头认证（新接口不接受 key 查询参数）。"""
        url = f"https://{self.qweather_host}{path}"
        data = await _aget_json(url, params, timeout, headers={"X-QW-Api-Key": self.qweather_key})
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(f"和风天气错误：{data.get('error')}")
        return data

    async def _qw_lookup(self, city: str, number: int = 8) -> list[dict[str, Any]]:
        try:
            geo = await self._qw_get(
                "/geo/v2/city/lookup", {"location": city, "number": number, "lang": "zh"}
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return []
            raise
        code = str(geo.get("code"))
        if code == "404":
            return []
        if code != "200":
            raise RuntimeError(f"和风城市查找失败（code={geo.get('code')}）")
        out: list[dict[str, Any]] = []
        for loc in geo.get("location") or []:
            try:
                name = loc.get("name") or city
                adm1 = loc.get("adm1") or ""
                adm2 = loc.get("adm2") or ""
                country = loc.get("country") or ""
                parts = [name]
                if adm2 and adm2 != name:
                    parts.append(adm2)
                if adm1 and adm1 not in (name, adm2):
                    parts.append(adm1)
                if country and country != "中国":
                    parts.append(country)
                place_parts = [p for p in (adm1, country) if p and p != name]
                out.append(
                    {
                        "source": "qw",
                        "name": name,
                        "display": " · ".join(parts),
                        "place": f"{name}（{' · '.join(place_parts)}）" if place_parts else name,
                        "admin1": adm1,
                        "admin2": adm2,
                        "country": country,
                        "timezone": loc.get("tz") or "",
                        "lat": round(float(loc["lat"]), 2),
                        "lon": round(float(loc["lon"]), 2),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    async def _qw_realtime(self, loc: dict[str, Any]) -> dict[str, Any]:
        lat, lon = loc["lat"], loc["lon"]

        cur, daily, alerts = await asyncio.gather(
            self._qw_get(
                f"/weather/v1/current/{lat}/{lon}", {"lang": "zh", "localTime": "true"}
            ),
            self._qw_get(
                f"/weather/v1/daily/{lat}/{lon}", {"days": "3", "lang": "zh", "localTime": "true"}
            ),
            self._qw_get(f"/weatheralert/v1/current/{lat}/{lon}", {"lang": "zh"}),
            return_exceptions=True,
        )
        days = (daily.get("days") or [])[:3] if isinstance(daily, dict) else []
        if isinstance(cur, BaseException) and not days:
            raise cur
        current = cur if isinstance(cur, dict) else {}
        if not (current or days):
            raise RuntimeError("和风天气未返回实时天气数据")

        cond = current.get("condition") or {}
        wind = current.get("wind") or {}
        wind_dir = _deg_to_dir((wind.get("direction") or {}).get("degree"))
        wind_scale = wind.get("scale")
        wind_txt = ""
        if wind_scale is not None:
            wind_txt = f"{wind_dir}风 {wind_scale} 级" if wind_dir else f"{wind_scale} 级"
        precip = current.get("precipitation") or {}
        observed_at = (
            current.get("validTime") or current.get("obsTime") or current.get("observationTime")
            or current.get("updateTime") or current.get("time") or ""
        )

        data: dict[str, Any] = {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "cond": cond.get("text") or "",
            "has_realtime": bool(current),
            "temp": _num((current.get("temperature") or {}).get("value")),
            "feels": _num((current.get("feelsLike") or {}).get("value")),
            "humidity": _pct_from_frac(current.get("humidity")),
            "wind": wind_txt,
            "pressure": _num((current.get("pressure") or {}).get("value")),
            "vis": _vis_km(current.get("visibility")),
            "precip": _num((precip.get("amount") or {}).get("value")),
            "observed_at": observed_at,
            "timezone": _time_zone(observed_at) or loc.get("timezone", "") if observed_at else "",
            "today": None,
            "days": [],
            "alarms": [],
            "tips": "",
            "source": "和风天气",
        }

        # 今日 + 后两天
        if days:
            data["today"] = self._qw_day_summary(days[0])
            for i, day in enumerate(days[1:3], 1):
                item = self._qw_day_summary(day)
                item["label"] = "明天" if i == 1 else "后天"
                data["days"].append(item)

        active_alerts = (alerts.get("alerts") or []) if isinstance(alerts, dict) else []
        now = datetime.now().astimezone()
        for a in active_alerts:
            mtype = str((a.get("messageType") or {}).get("code") or "").lower()
            if mtype == "cancel":
                continue
            expire_time = a.get("expireTime") or a.get("expire_time")
            if _alarm_expired(expire_time, now):
                continue
            data["alarms"].append(
                {
                    "title": a.get("headline") or "气象预警",
                    "body": str(a.get("description") or ""),
                    "sender": str(a.get("senderName") or ""),
                    "expire_time": expire_time,
                    "expire": _alarm_time_text(expire_time),
                    "defense": str(a.get("instruction") or ""),
                }
            )
        return data

    @staticmethod
    def _qw_day_summary(day: dict[str, Any]) -> dict[str, Any]:
        daytime = day.get("daytime") or {}
        nighttime = day.get("nighttime") or {}
        dtext = _combine_day_night(
            (daytime.get("condition") or {}).get("text") or "",
            (nighttime.get("condition") or {}).get("text") or "",
        )
        astro = day.get("astro") or {}
        sun = ""
        sunrise, sunset = _hm_of(astro.get("sunrise") or ""), _hm_of(astro.get("sunset") or "")
        if sunrise or sunset:
            sun = f"日出 {sunrise or '?'} · 日落 {sunset or '?'}"
        return {
            "label": "今日",
            "date": _md_of(day.get("forecastStartTime") or ""),
            "weekday": _weekday_of(day.get("forecastStartTime") or ""),
            "text": dtext,
            "low": _num((day.get("temperatureMin") or {}).get("value")),
            "high": _num((day.get("temperatureMax") or {}).get("value")),
            "pop": _pct_from_frac((daytime.get("precipitation") or {}).get("probability")),
            "sun": sun,
        }

    async def _qw_forecast(self, loc: dict[str, Any], days: int = 7) -> dict[str, Any]:
        lat, lon = loc["lat"], loc["lon"]
        d = await self._qw_get(
            f"/weather/v1/daily/{lat}/{lon}",
            {"days": str(days), "lang": "zh", "localTime": "true"},
        )
        items = []
        for i, day in enumerate((d.get("days") or [])[:days]):
            item = self._qw_day_summary(day)
            if i == 0:
                item["label"] = "今日"
            elif i == 1:
                item["label"] = "明天"
            elif i == 2:
                item["label"] = "后天"
            elif not item.get("weekday"):
                item["label"] = f"第{i + 1}天"
            else:
                item["label"] = item["weekday"]
            items.append(item)
        if not items:
            raise RuntimeError("和风天气未返回预报数据")
        return {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "days": items,
            "source": "和风天气",
        }

    async def _qw_air_detail(self, lat: float, lon: float) -> dict[str, Any] | None:
        air = await self._qw_get(
            f"/airquality/v1/current/{lat}/{lon}", {"lang": "zh"}
        )
        indexes = air.get("indexes") or []
        if not indexes:
            return None
        priority = {"cn-mee": 0, "us-epa": 1, "qaqi": 2}
        idx = min(indexes, key=lambda index: priority.get(index.get("code"), 3))
        value = str(idx.get("aqiDisplay") or _num(idx.get("aqi")))
        if not value:
            return None
        name = str(idx.get("name") or "")
        code = str(idx.get("code") or "").strip()
        standard = f"{name}（{code}）" if name and code else name or code
        category = _aqi_category(value, idx.get("category"), code if code.casefold() == "cn-mee" else standard)
        pollutant = idx.get("primaryPollutant") or {}
        primary = pollutant.get("name") or pollutant.get("code") or ""
        parts = []
        for p in air.get("pollutants") or []:
            conc = (p.get("concentration") or {})
            v = _num(conc.get("value"))
            if v:
                parts.append(f"{(p.get('name') or p.get('code', '')).replace(' ', '')} {v}{conc.get('unit', '')}")
        health = idx.get("health") or {}
        advice = health.get("advice") or {}
        return {
            "value": value,
            "category": category,
            "primary": primary,
            "pollutants": " · ".join(parts),
            "advice": "\n".join(dict.fromkeys(str(item) for item in (
                health.get("effect"), advice.get("effect"), advice.get("generalPopulation"),
                advice.get("sensitivePopulation"),
            ) if item)),
            "standard": standard,
            "observed_at": air.get("observationTime") or air.get("updateTime") or "",
            "source": "和风天气",
        }

    async def _qw_air(self, loc: dict[str, Any]) -> dict[str, Any]:
        detail = await self._qw_air_detail(loc["lat"], loc["lon"])
        if not detail:
            raise RuntimeError("和风天气未返回空气质量数据")
        detail["place"] = loc.get("place") or loc.get("name", "")
        return detail

    async def _qw_minutely(self, loc: dict[str, Any]) -> str:
        try:
            data = await self._qw_get(
                "/v7/minutely/5m",
                {"location": f"{loc['lon']},{loc['lat']}", "lang": "zh"},
            )
            summary = data.get("summary")
            if str(data.get("code")) == "200" and isinstance(summary, str):
                return summary.strip()
        except Exception:
            pass
        return ""

    async def _qw_rain(self, loc: dict[str, Any]) -> dict[str, Any]:
        lat, lon = loc["lat"], loc["lon"]
        h, summary = await asyncio.gather(
            self._qw_get(
                f"/weather/v1/hourly/{lat}/{lon}",
                {"hours": "24", "lang": "zh", "localTime": "true"},
            ),
            self._qw_minutely(loc),
            return_exceptions=True,
        )
        if isinstance(h, BaseException):
            raise h
        hours = h.get("hours") or []
        if not hours:
            raise RuntimeError("和风天气未返回小时预报数据")
        entries = []
        for item in hours[:24]:
            precip = item.get("precipitation") or {}
            prob = precip.get("probability")
            amount = (precip.get("amount") or {}).get("value")
            cond_text = (item.get("condition") or {}).get("text") or ""
            ptype = QW_PRECIP_TYPES.get(precip.get("type"), "")
            entries.append(
                {
                    "time": item.get("forecastTime") or "",
                    "temp": _num((item.get("temperature") or {}).get("value")),
                    "text": cond_text or ptype,
                    "pop": _pct_from_frac(prob),
                    "mm": _num(amount),
                }
            )
        return {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "timezone": _time_zone(entries[0]["time"]) or loc.get("timezone", ""),
            "entries": entries,
            "source": "和风天气",
            **({"minutely_summary": summary} if isinstance(summary, str) and summary else {}),
        }

    # ---------------- 数据源 2：中国天气网（零 Key，国内直连） ----------------


    async def _cn_lookup(self, city: str) -> list[dict[str, Any]]:
        raw = await _aget_bytes(CN_SEARCH_URL, {"cityname": city}, timeout=10.0, referer=CN_REFERER)
        stations = self._parse_cn_search(_decode(raw))
        out = []
        for station_id, name, region, aliases in stations:
            display = f"{name}（{region}）" if region and region != name else name
            out.append(
                {
                    "source": "cn",
                    "station_id": station_id,
                    "name": name,
                    "display": display,
                    "place": display,
                    "region": region,
                    "aliases": aliases,
                }
            )
        return out

    async def _cn_index(self, loc: dict[str, Any]) -> dict[str, Any]:
        """weather_index 一次返回实况(dataSK)/今日预报(cityDZ)/预警(alarmDZ)/生活指数(dataZS)/多日预报(fc)。"""
        raw = await _aget_bytes(
            CN_INDEX_URL.format(loc["station_id"]), timeout=13.0, referer=CN_REFERER
        )
        text = _decode(raw)
        return {
            "sk": _extract_json_var(text, "dataSK"),
            "dz": (_extract_json_var(text, "cityDZ").get("weatherinfo") or {}),
            "fc": _extract_json_var(text, "fc").get("f") or [],
            "zs": (_extract_json_var(text, "dataZS").get("zs") or {}),
            "alarms": _extract_json_var(text, "alarmDZ").get("w") or [],
        }

    async def _cn_realtime(self, loc: dict[str, Any]) -> dict[str, Any]:
        idx = await self._cn_index(loc)
        sk, fc, dz = idx["sk"], idx["fc"], idx["dz"]
        has_realtime = any(
            sk.get(key) not in (None, "") for key in ("weather", "temp", "SD", "sd", "WD", "WS", "qy")
        )
        today = self._cn_day_item(fc[0], "今日") if fc else self._cn_today(dz)
        if not has_realtime and not today:
            raise RuntimeError("中国天气网未返回实况或日预报")
        data = {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "has_realtime": has_realtime,
            "today": today,
            "days": [
                self._cn_day_item(item, label)
                for item, label in zip(fc[1:3], ("明天", "后天"))
            ],
            "alarms": self._cn_alarms(idx["alarms"]),
            "tips": self._cn_tips(idx["zs"]),
            "aqi": self._cn_air_detail(sk),
            "source": "中国天气网",
        }
        if has_realtime:
            data.update(
                cond=str(sk.get("weather") or "").strip() or dz.get("weather") or "",
                temp=_num(sk.get("temp")),
                humidity=str(sk.get("SD") or sk.get("sd") or "").strip(),
                wind=f"{sk.get('WD') or ''} {sk.get('WS') or ''}".strip(),
                pressure=_num(sk.get("qy")),
                observed_at=" ".join(str(sk[key]) for key in ("date", "time") if sk.get(key)),
            )
        return data

    async def _cn_forecast(self, loc: dict[str, Any], days: int = 7) -> dict[str, Any]:
        idx = await self._cn_index(loc)
        fc = idx["fc"]
        if not fc:
            raise RuntimeError("中国天气网未返回预报数据")
        items = []
        for i, item in enumerate(fc[:days]):
            if i == 0:
                label = "今日"
            elif i == 1:
                label = "明天"
            elif i == 2:
                label = "后天"
            else:
                label = str(item.get("fj") or "").strip() or f"第{i + 1}天"
            items.append(self._cn_day_item(item, label))
        return {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "days": items,
            "source": "中国天气网",
        }

    async def _cn_air(self, loc: dict[str, Any]) -> dict[str, Any]:
        idx = await self._cn_index(loc)
        detail = self._cn_air_detail(idx["sk"])
        if detail is None:
            raise RuntimeError("中国天气网未返回该站点 AQI 数据")
        return {**detail, "place": loc.get("place") or loc.get("name", "")}

    @staticmethod
    def _cn_air_detail(sk: dict[str, Any]) -> dict[str, Any] | None:
        value = _num(sk.get("aqi"))
        if not value:
            return None
        standard = str(sk.get("aqi_standard") or "")
        return {
            "value": value,
            "category": _aqi_category(value, sk.get("aqi_category"), standard),
            "primary": sk.get("primary_pollutant") or "",
            "pollutants": sk.get("pollutants") or "",
            "advice": sk.get("aqi_advice") or "",
            "standard": standard,
            "observed_at": " ".join(str(sk[key]) for key in ("date", "time") if sk.get(key)),
            "source": "中国天气网",
        }

    @staticmethod
    def _cn_today(dz: dict[str, Any]) -> dict[str, Any] | None:
        text = dz.get("weather") or ""
        low = _num(dz.get("tempn"))
        high = _num(dz.get("temp"))
        if not (text or low or high):
            return None
        return {"label": "今日", "text": text, "low": low, "high": high}

    @staticmethod
    def _cn_day_item(item: dict[str, Any], label: str) -> dict[str, Any]:
        dtext = _combine_day_night(_cn_code_text(item.get("fa")), _cn_code_text(item.get("fb")))
        return {
            "label": label,
            "date": str(item.get("fi") or ""),
            "weekday": "",
            "text": dtext,
            "low": _num(item.get("fd")),
            "high": _num(item.get("fc")),
            "pop": "",
            "sun": "",
        }

    @staticmethod
    def _cn_tips(zs: dict[str, Any]) -> str:
        idx_parts = []
        for key, label in (("ct", "穿衣"), ("uv", "紫外线"), ("gm", "感冒")):
            hint = str(zs.get(f"{key}_hint") or "").strip()
            if hint:
                idx_parts.append(f"{label} {hint}")
        return " · ".join(idx_parts)

    @staticmethod
    def _cn_alarms(alarms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        now = datetime.now().astimezone()
        for alarm in alarms:
            if str(alarm.get("messageType") or "").lower() == "cancel":
                continue
            title = str(alarm.get("title") or alarm.get("w13") or "").strip()
            if not title:
                title = f"{alarm.get('w1', '')}发布{alarm.get('w5', '')}{alarm.get('w7', '')}色预警"
            expire_time = alarm.get("expireTime") or alarm.get("expire_time")
            if _alarm_expired(expire_time, now):
                continue
            result.append(
                {
                    "title": title,
                    "body": str(alarm.get("text") or alarm.get("w9") or "").strip(),
                    "expire_time": expire_time,
                    "expire": _alarm_time_text(expire_time),
                    "defense": str(alarm.get("instruction") or "").strip(),
                }
            )
        return result

    @staticmethod
    def _parse_cn_search(text: str) -> list[tuple[str, str, str, list[str]]]:
        """解析搜索接口：([{"ref":"站号~拼音~中文名~英文名~...~省市"}])

        只保留 9 位数字站号的城市级结果（排除景点/街道级条目）。
        """
        try:
            m = re.search(r"\((\[.*\])\)", text, re.DOTALL)
            if not m:
                return []
            items = json.loads(m.group(1))
            result = []
            seen = set()
            for item in items:
                ref = (item.get("ref") or "").split("~")
                if len(ref) < 3 or not ref[0] or not ref[2]:
                    continue
                if not (len(ref[0]) == 9 and ref[0].isdigit()):
                    continue  # 城市级站号固定 9 位
                region = ref[9].strip() if len(ref) > 9 and ref[9] else ""
                key = (ref[0], ref[2])
                if key in seen:
                    continue
                seen.add(key)
                aliases = [ref[i].strip() for i in (1, 3) if i < len(ref) and ref[i].strip()]
                result.append((ref[0], ref[2], region, aliases))
            return result
        except Exception:
            return []

    # ---------------- 数据源 3：Open-Meteo（兜底，海外服务器） ----------------


    async def _om_lookup(self, city: str) -> list[dict[str, Any]]:
        language = "en" if re.search(r"[a-z]", city, re.IGNORECASE) and city.isascii() else "zh"
        geo = await _aget_json(
            OM_GEO_URL, {"name": city, "count": 8, "language": language, "format": "json"}
        )
        out = []
        for loc in geo.get("results") or []:
            try:
                name = loc["name"]
                parts = dict.fromkeys(
                    part for part in (loc.get("country"), loc.get("admin1"), loc.get("admin2"), name)
                    if part
                )
                place = " ".join(parts)
                out.append(
                    {
                        "source": "om",
                        "name": name,
                        "display": place,
                        "place": place,
                        "admin1": loc.get("admin1") or "",
                        "admin2": loc.get("admin2") or "",
                        "admin3": loc.get("admin3") or "",
                        "country": loc.get("country") or "",
                        "timezone": loc.get("timezone") or "",
                        "lat": round(float(loc["latitude"]), 2),
                        "lon": round(float(loc["longitude"]), 2),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    async def _om_fetch(self, loc: dict[str, Any], days: int, *, current: bool = False) -> dict:
        daily = "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        params = {
            "latitude": loc["lat"],
            "longitude": loc["lon"],
            "timezone": "auto",
            "forecast_days": days,
            "daily": daily,
        }
        if current:
            params["daily"] += ",sunrise,sunset"
            params["current"] = (
                "temperature_2m,relative_humidity_2m,apparent_temperature,"
                "weather_code,wind_speed_10m,wind_direction_10m,pressure_msl,precipitation"
            )
        return await _aget_json(OM_FORECAST_URL, params)

    async def _om_realtime(self, loc: dict[str, Any]) -> dict[str, Any]:
        weather = await self._om_fetch(loc, 3, current=True)
        cur = weather.get("current") or {}
        days = self._om_day_items(weather.get("daily") or {}, 3)
        if not (cur or days):
            raise RuntimeError("Open-Meteo 未返回实时天气数据")
        code = cur.get("weather_code")
        wind_dir = _deg_to_dir(cur.get("wind_direction_10m"))
        wind_speed = _num(cur.get("wind_speed_10m"))
        wind = ""
        if wind_speed:
            level = f"{_beaufort(float(wind_speed))} 级"
            wind = f"{wind_dir}风 {level}" if wind_dir else level
        return {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "has_realtime": bool(cur),
            "cond": WMO_CODES.get(code, ""),
            "temp": _num(cur.get("temperature_2m")),
            "feels": _num(cur.get("apparent_temperature")),
            "humidity": _pct(cur.get("relative_humidity_2m")),
            "wind": wind,
            "pressure": _num(cur.get("pressure_msl")),
            "precip": _num(cur.get("precipitation")),
            "observed_at": cur.get("time") or "",
            "timezone": weather.get("timezone") or loc.get("timezone", ""),
            "today": days[0] if days else None,
            "days": days[1:],
            "source": "Open-Meteo",
        }

    @staticmethod
    def _om_day_items(daily: dict[str, Any], days: int) -> list[dict[str, Any]]:
        def at(key: str, index: int):
            values = daily.get(key) or []
            return values[index] if index < len(values) else None

        dates = daily.get("time") or []
        codes = daily.get("weather_code") or []
        items = []
        for i in range(min(days, max(len(dates), len(codes)))):
            date = str(at("time", i) or "")
            weekday = _weekday_of(date)
            label = ("今日", "明天", "后天")[i] if i < 3 else weekday or f"第{i + 1}天"
            sunrise = _hm_of(at("sunrise", i))
            sunset = _hm_of(at("sunset", i))
            sun = f"日出 {sunrise or '?'} · 日落 {sunset or '?'}" if sunrise or sunset else ""
            items.append(
                {
                    "label": label,
                    "date": _md_of(date),
                    "weekday": weekday,
                    "text": WMO_CODES.get(at("weather_code", i), "未知"),
                    "low": _num(at("temperature_2m_min", i)),
                    "high": _num(at("temperature_2m_max", i)),
                    "pop": _pct(at("precipitation_probability_max", i)),
                    "sun": sun,
                }
            )
        return items

    async def _om_forecast(self, loc: dict[str, Any], days: int = 7) -> dict[str, Any]:
        weather = await self._om_fetch(loc, days)
        items = self._om_day_items(weather.get("daily") or {}, days)
        if not items:
            raise RuntimeError("Open-Meteo 未返回预报数据")
        return {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "days": items,
            "source": "Open-Meteo",
        }

    async def _om_air(self, loc: dict[str, Any]) -> dict[str, Any]:
        w = await _aget_json(
            OM_AIR_URL,
            {
                "latitude": loc["lat"],
                "longitude": loc["lon"],
                "current": "us_aqi,pm10,pm2_5,carbon_monoxide,nitrogen_dioxide,sulphur_dioxide,ozone",
                "timezone": "auto",
            },
        )
        cur = w.get("current") or {}
        value = _num(cur.get("us_aqi"))
        if not value:
            raise RuntimeError("Open-Meteo 未返回空气质量数据")
        units = w.get("current_units") or {}
        parts = []
        for key, label in (
            ("pm2_5", "PM2.5"),
            ("pm10", "PM10"),
            ("carbon_monoxide", "CO"),
            ("ozone", "O3"),
            ("nitrogen_dioxide", "NO2"),
            ("sulphur_dioxide", "SO2"),
        ):
            v = _num(cur.get(key))
            if v:
                parts.append(f"{label} {v} {units.get(key) or 'μg/m³'}")
        return {
            "place": loc.get("place") or loc.get("name", ""),
            "value": value,
            "category": "",
            "primary": "",
            "pollutants": " · ".join(parts),
            "advice": "",
            "standard": "US AQI（US EPA）",
            "observed_at": cur.get("time") or "",
            "timezone": w.get("timezone") or loc.get("timezone", ""),
            "source": "Open-Meteo",
        }

    async def _om_rain(self, loc: dict[str, Any]) -> dict[str, Any]:
        w = await _aget_json(
            OM_FORECAST_URL,
            {
                "latitude": loc["lat"],
                "longitude": loc["lon"],
                "hourly": "precipitation,precipitation_probability,weather_code,temperature_2m",
                "forecast_hours": 24,
                "timezone": "auto",
            },
        )
        hourly = w.get("hourly") or {}
        times = hourly.get("time") or []
        if not times:
            raise RuntimeError("Open-Meteo 未返回小时降水数据")
        mms = hourly.get("precipitation") or []
        pops = hourly.get("precipitation_probability") or []
        codes = hourly.get("weather_code") or []
        temps = hourly.get("temperature_2m") or []
        entries = []
        for i, time in enumerate(times[:24]):
            entries.append(
                {
                    "time": str(time),
                    "temp": _num(temps[i] if i < len(temps) else None),
                    "text": WMO_CODES.get(codes[i], "") if i < len(codes) else "",
                    "pop": _pct(pops[i] if i < len(pops) else None),
                    "mm": _num(mms[i] if i < len(mms) else None),
                }
            )
        return {
            "city": loc.get("name", ""),
            "place": loc.get("place") or loc.get("name", ""),
            "timezone": w.get("timezone") or loc.get("timezone", ""),
            "entries": entries,
            "source": "Open-Meteo",
        }
