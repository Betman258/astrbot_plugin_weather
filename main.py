"""AstrBot 天气工具入口。"""

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .city_store import CityStore
from .weather import WeatherService, WeatherUnavailable, format_result


def _clean_city(city: str) -> str:
    return (city or "").strip().strip("'\"“”‘’").strip()


def _user_key(event: AstrMessageEvent) -> str | None:
    sender = str(event.get_sender_id() or "").strip()
    if not sender:
        return None
    platform = str(
        getattr(event, "get_platform_id", lambda: "")()
        or getattr(event, "get_platform_name", lambda: "")()
        or ""
    ).strip()
    return f"{platform}:{sender}" if platform else sender


class WeatherPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        config = config or {}
        self.default_city = _clean_city(config.get("default_city", ""))
        key = (config.get("qweather_api_key") or "").strip()
        host = (config.get("qweather_api_host") or "").strip()
        host = host.removeprefix("https://").removeprefix("http://").rstrip("/")
        if key and not host:
            logger.warning("天气插件需要同时配置和风 API Key 和专属域名。")
        self.weather = WeatherService(key, host)
        self.cities = CityStore(StarTools.get_data_dir() / "user_cities.json")

    async def _query_text(self, event: AstrMessageEvent, city: str, kind: str, days: int = 7) -> str:
        try:
            location = _clean_city(city)
            if not location and (user_key := _user_key(event)) is not None:
                location = await self.cities.get(user_key)
            location = location or self.default_city
            if not location:
                return "还没有可用的默认天气城市，请询问用户想查询哪个城市。"
            return format_result(kind, await self.weather.query(kind, location, days))
        except WeatherUnavailable as exc:
            return str(exc)
        except Exception:
            logger.exception("天气插件查询失败")
            return "天气查询失败，请稍后重试。"

    @filter.llm_tool(name="get_weather")
    async def get_weather(self, event: AstrMessageEvent, city: str = "", view: str = "current", days: int = 7) -> str:
        """查询实时天气、日预报或未来 24 小时逐小时天气。

        Args:
            city(string): 城市或区县名称；若用户提到街道、地铁站或地标，请先换算为对应的市或区县。留空时优先使用个人默认城市，其次使用全局默认城市。
            view(string): current 返回实况、三天趋势和生效预警，daily 返回日预报，hourly_rain（别名 hourly）返回未来 24 小时逐小时温度、天气和降水趋势，配置和风时附带可用的未来 2 小时分钟级降水摘要。默认 current。
            days(number): daily 的预报天数，3 至 10 的整数，默认 7。
        """
        if view == "hourly":
            view = "hourly_rain"
        if view not in ("current", "daily", "hourly_rain"):
            return "请选择 current（实时天气）、daily（日预报）或 hourly_rain（逐小时天气）。"
        if view == "daily":
            try:
                count = int(days)
                if not 3 <= count <= 10 or float(days) != count:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                return "请提供 3 至 10 之间的整数作为预报天数。"
            return await self._query_text(event, city, view, count)
        return await self._query_text(event, city, view)

    @filter.llm_tool(name="get_air_quality")
    async def get_air_quality(self, event: AstrMessageEvent, city: str = "") -> str:
        """查询空气质量指数和数据源提供的污染物、等级与指引。

        Args:
            city(string): 城市或区县名称；若用户提到街道、地铁站或地标，请先换算为对应的市或区县。留空时优先使用个人默认城市，其次使用全局默认城市。
        """
        return await self._query_text(event, city, "air")

    @filter.llm_tool(name="set_user_city")
    async def set_user_city(self, event: AstrMessageEvent, action: str = "set", city: str = "") -> str:
        """设置或清除用户的个人默认天气城市。当用户明确要求记住/修改，或首次表明、回答自己常住地时可调用保存；仅临时查询外地天气时不要覆盖个人默认城市。

        Args:
            action(string): set 用于设置，clear 仅在用户明确要求清除时使用。默认 set。
            city(string): 设置时提供城市或区县名称；若用户提到街道、地铁站或地标，请先换算为对应的市或区县。出现多个候选时，请先向用户确认省市。
        """
        try:
            user_key = _user_key(event)
            if user_key is None:
                return "无法识别当前用户，无法保存或清除默认城市"
            if action == "clear":
                await self.cities.clear(user_key)
                return "已清除你的个人默认天气城市。"
            if action != "set":
                return "请选择 set（设置）或 clear（清除）。"
            city = _clean_city(city)
            if not city:
                return "请提供要记住的城市名称。"
            candidates = await self.weather.find_city(city)
            if not candidates:
                return f"暂时无法定位“{city}”，请确认城市名称或补充省市后重试。"
            if len(candidates) > 1:
                names = "\n".join(f"- {loc.get('display') or loc['name']}" for loc in candidates[:8])
                return f"“{city}”有多个候选城市，请向用户确认省市后再调用：\n{names}"
            location = candidates[0]
            await self.cities.set(user_key, location)
            return f"已将你的默认天气城市设为{location.get('display') or location['name']}。"
        except WeatherUnavailable as exc:
            return str(exc)
        except Exception:
            logger.exception("天气插件无法更新个人默认城市")
            return "更新个人默认天气城市失败，请稍后重试。"
