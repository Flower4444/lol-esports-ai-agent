# LoL 电竞赛事 AI 智能体（QQ Bot）

基于 **Riot Games Open Access (powered by GRID)** 官方电竞数据、**AstrBot** 与 **大语言模型工具调用（Tool Calling）** 构建的《英雄联盟》赛事查询与深度复盘智能体，支持通过 Docker Compose 一键部署并接入 QQ 私聊与群聊。

## 系统架构

```text
QQ 用户消息 ──► NapCat (OneBot v11) ──► AstrBot 智能体网关
                                           ├── 大语言模型（语义参数归一化 + 战报归纳）
                                           └── 自定义插件 astrbot_plugin_lol
                                                 ├── GRID GraphQL API（赛程 / 局内战绩 / BP）
                                                 ├── Riot Data Dragon（官方中文英雄名映射）
                                                 └── SQLite 多级缓存（限流防护 / 秒级响应）