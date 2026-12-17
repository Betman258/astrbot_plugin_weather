# 纯聊天天气查询（astrbot_plugin_chat_weather）

为 AstrBot 提供 2 个 AI 工具，注册 0 条聊天命令。在对话中直接问 AI 即可，工具把干净的纯文本查询结果交回给 AI，由 AI 用自然语言回答。

## 特点

- **零命令纯聊天**：不用记 `/天气` 这类指令格式，像平时聊天一样直接提问。
- **免 Key 开箱即用**：不填任何密钥也能直接查国内外天气；如需更细的官方预警与国内空气质量，再选填和风天气 Key 升级即可。
- **三路数据源自动兜底**：按和风天气、中国天气网、Open-Meteo 顺序自动切换，单源不可用时不轻易报错。
- **个人城市记忆与重名确认**：按用户分别记住常用城市；遇到重名地名（如“朝阳”）会列出省市候选，不乱猜。
- **轻量零依赖**：仅使用 Python 标准库与 AstrBot API，不引入第三方依赖。

## 使用方法

在 AstrBot 中启用插件及模型工具调用，然后直接对 AI 说：

| 示例 | 工具 |
| --- | --- |
| 北京今天天气怎么样，有预警吗？ | `get_weather(view="current")`，实况、三天趋势和生效预警 |
| 杭州未来十天天气怎么样？ | `get_weather(view="daily", days=10)`，支持 3 至 10 天，默认 7 天 |
| 杭州今天几点日出，明天几点日落？ | `get_weather(view="current")` 或 `get_weather(view="daily")`，数据可用时显示日出日落 |
| 广州接下来 24 小时什么时候下雨？ | `get_weather(view="hourly")`，逐小时温度、天气和降水，首行标明日期与时区 |
| 石家庄今天空气质量怎么样？ | `get_weather(view="air")`，显示 AQI 和数据源提供的标准、污染物、等级与指引 |
| 以后查天气默认用杭州 | `set_user_city(action="set", city="杭州")` |
| 清除我的默认天气城市 | `set_user_city(action="clear")` |

地点按本次指定、个人默认城市、全局默认城市的顺序选择。都没有时，工具会请 AI 询问城市。保存重名城市时，工具会返回最多 8 个候选，请用户确认省市。设置时漏填城市会提示补充。输入“北京朝阳”这样的限定地名时，数据源须核对省市后才能返回天气。

## 配置

在 AstrBot Web 面板的插件配置页填写：

| 配置项 | 用途 |
| --- | --- |
| `qweather_api_key` | 和风天气 API Key，可选 |
| `qweather_api_host` | 和风天气控制台分配的专属域名，与 Key 一起填写 |
| `default_city` | 可选的全局默认城市 |

数据按和风天气 v1、中国天气网、Open-Meteo 的顺序获取。和风天气需要同时配置 Key 和 Host。逐小时降水由和风天气或 Open-Meteo 提供。各数据源都无法提供实况时，工具会在有可用预报的情况下标明“仅有日预报”。预警如有失效时间和防御指南，会随结果显示。不同数据源可使用不同的 AQI 标准，Open-Meteo 提供 US AQI。

个人默认城市保存在 AstrBot 插件数据目录的 `user_cities.json`，按用户分别保存。从旧版升级后，请重新设置旧版记住的个人城市。插件只使用 Python 标准库和 AstrBot API。

## 协议与致谢

本项目基于 [xiaowan138/astrbot_plugin_weather](https://github.com/xiaowan138/astrbot_plugin_weather)（MIT License）二次开发与重构，沿用 MIT 协议并保留原作者版权声明。
