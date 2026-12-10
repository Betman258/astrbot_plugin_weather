# AstrBot 天气查询

为 AstrBot 提供 3 个 AI 工具，注册 0 条聊天命令。在对话中直接提问即可，工具把查询结果以纯文本交给 AI。

## 使用方法

在 AstrBot 中启用插件及模型工具调用，然后直接对 AI 说：

| 示例 | 工具 |
| --- | --- |
| 北京今天天气怎么样，有预警吗？ | `get_weather(view="current")`，实况、三天趋势和生效预警 |
| 杭州未来十天天气怎么样？ | `get_weather(view="daily", days=10)`，支持 3 至 10 天，默认 7 天 |
| 广州接下来 24 小时什么时候下雨？ | `get_weather(view="hourly_rain")`，逐小时降水，首行标明日期与时区 |
| 石家庄今天空气质量怎么样？ | `get_air_quality`，显示 AQI 和数据源提供的标准、污染物、等级与指引 |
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
