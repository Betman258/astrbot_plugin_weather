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

    async def _query_text(self, event: AstrMessageEvent, city: str, kind: str, days: int = 7, region: str = "") -> str:
        try:
            location = _clean_city(city)
            region = _clean_city(region) if location else ""
            if not location and (user_key := _user_key(event)) is not None:
                location = await self.cities.get(user_key)
            location = location or self.default_city
            if not location:
                return "还没有可用的默认天气城市，请询问用户想查询哪个城市。"
            return format_result(kind, await self.weather.query(kind, location, days, region))
        except WeatherUnavailable as exc:
            return str(exc)
        except Exception:
            logger.exception("天气插件查询失败")
            return "天气查询失败，请稍后重试。"

    @filter.llm_tool(name="get_weather")
    async def get_weather(
        self, event: AstrMessageEvent, city: str = "", view: str = "", days: int | None = None, region: str = "",
    ) -> str:
        """查询天气概况、多日预报、逐小时天气或空气质量。

        Args:
            city(string): 城市或区县名称；若用户提到街道、地铁站或地标，请先换算为对应的市或区县。留空时优先使用个人默认城市，其次使用全局默认城市。
            view(string): 可选 current、daily、hourly、air。current（默认，近期概况）返回实况、今明后三天趋势与生效预警，问此刻、今天、明天、后天或预警时使用；daily 返回从今天起 3 至 10 天多日预报，问 4 天以上或下周时使用；current 和 daily 包含月相及可用的日出日落、月出月落和紫外线指数；hourly 返回未来 24 小时逐小时温度、天气和降水（配和风时含 2 小时分钟级降雨）；air 专查空气质量指数、污染物与指引（同时问天气和空气时，可先查 current，结果未含空气质量再补查 air）。
            days(number): 多日预报天数（含今天），3 至 10 的整数，仅适用于 daily（未填 view 但传了 days 时自动按 daily 查询；单选 daily 时默认 7）。
            region(string): 所属国家、省或市。已知所属地区或用户确认候选后，将城市名和所属地区分别填入 city 和 region。
        """
        selected = (view or "").strip()
        if not selected:
            selected = "daily" if days is not None else "current"
        if selected == "hourly_rain":
            selected = "hourly"
        if selected not in ("current", "daily", "hourly", "air"):
            return "请选择 current（近期概况）、daily（多日预报）、hourly（逐小时天气）或 air（空气质量）。"
        if selected != "daily":
            if days is not None:
                return "days 参数仅适用于 daily（多日预报），查多天预报请省略 view 或使用 view='daily'。"
            return await self._query_text(event, city, selected, region=region)
        raw_days = 7 if days is None else days
        try:
            count = int(raw_days)
            if not 3 <= count <= 10 or float(raw_days) != count:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            return "请提供 3 至 10 之间的整数作为预报天数。"
        return await self._query_text(event, city, selected, count, region)

    @filter.llm_tool(name="set_user_city")
    async def set_user_city(
        self, event: AstrMessageEvent, action: str = "set", city: str = "", region: str = "",
    ) -> str:
        """设置或清除用户的个人默认天气城市。

        仅当用户明确要求记住或设为默认城市，或确认了保存提示时，才调用 set。
        “我住深圳”等日常提及、回答住在哪里或临时查询天气，都不表示同意保存。

        Args:
            action(string): set 用于设置，clear 仅在用户明确要求清除时使用。默认 set。
            city(string): 设置时提供城市或区县名称；若用户提到街道、地铁站或地标，请先换算为对应的市或区县。出现多个候选时，请先向用户确认所属地区。
            region(string): 所属国家、省或市。用户确认候选后，将城市名和所属地区分别填入 city 和 region。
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
            location = await self.weather.find_city(city, _clean_city(region))
            await self.cities.set(user_key, location)
            return f"已将你的默认天气城市设为{location.get('display') or location['name']}。"
        except WeatherUnavailable as exc:
            return str(exc)
        except Exception:
            logger.exception("天气插件无法更新个人默认城市")
            return "更新个人默认天气城市失败，请稍后重试。"
