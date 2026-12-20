import os
import re
import json
import time
import sqlite3
import requests
from typing import Any, Optional
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import register, Star, Context

CENTRAL_URL = "https://api-op.grid.gg/central-data/graphql"
STATE_URL = "https://api-op.grid.gg/live-data-feed/series-state/graphql"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lol_cache.db")


def _init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_cache (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at REAL NOT NULL,
                is_final INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()


def _get_cache(cache_key: str, ttl_seconds: int) -> Optional[Any]:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT payload, updated_at, is_final FROM api_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    if not row:
        return None
    payload, updated_at, is_final = row
    if is_final == 1 or (time.time() - updated_at) < ttl_seconds:
        return json.loads(payload)
    return None


def _set_cache(cache_key: str, data: Any, is_final: bool = False):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO api_cache (cache_key, payload, updated_at, is_final)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at,
                is_final = excluded.is_final
            """,
            (cache_key, json.dumps(data, ensure_ascii=False), time.time(), 1 if is_final else 0),
        )
        conn.commit()


def _clear_schedule_cache():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM api_cache WHERE cache_key LIKE 'series_pages_%'")
        conn.commit()


def _get_champ_zh_map() -> dict[str, str]:
    """从拳头官方 Data Dragon 获取英雄中英文映射，缓存 7 天"""
    cache_key = "ddragon_champ_zh_map"
    cached = _get_cache(cache_key, ttl_seconds=86400 * 7)
    if cached:
        return cached

    mapping: dict[str, str] = {}
    try:
        ver = requests.get("https://ddragon.leagueoflegends.com/api/versions.json", timeout=8).json()[0]
        en_data = requests.get(f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/en_US/champion.json", timeout=10).json()["data"]
        zh_data = requests.get(f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/zh_CN/champion.json", timeout=10).json()["data"]
        for key_id, en_info in en_data.items():
            zh_info = zh_data.get(key_id, {})
            zh_name = zh_info.get("name", "").strip()
            zh_title = zh_info.get("title", "").strip()
            full_zh = f"{zh_name}·{zh_title}" if (zh_name and zh_title) else (zh_name or zh_title or en_info["name"])
            mapping[en_info["name"].lower()] = full_zh
            mapping[key_id.lower()] = full_zh
        if mapping:
            _set_cache(cache_key, mapping, is_final=False)
    except Exception:
        pass
    return mapping


def _champ_label(en_name: Optional[str], champ_map: dict[str, str]) -> str:
    if not en_name:
        return "未知"
    zh = champ_map.get(en_name.lower())
    return f"{zh}({en_name})" if zh else en_name


def _fmt_duration(iso_dur: Optional[str]) -> str:
    if not iso_dur:
        return "未知"
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", str(iso_dur))
    if not m:
        return str(iso_dur)
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(float(m.group(3) or 0))
    if h > 0:
        return f"{h}小时{mins}分{secs}秒"
    return f"{mins}分{secs}秒"


def _fmt_gold(val: Any) -> str:
    if val is None:
        return "-"
    num = float(val)
    if abs(num) >= 1000:
        return f"{num / 1000:.1f}k"
    return str(int(num))


def _fmt_objectives(objs: list[dict]) -> str:
    items = []
    for o in objs:
        count = int(o.get("completionCount") or 0)
        otype = str(o.get("type") or "").strip()
        if count > 0 and otype:
            items.append(f"{otype}:{count}")
    return " / ".join(items) if items else "无记录"


def _get_headers() -> dict:
    key = (os.getenv("GRID_API_KEY") or "").strip()
    return {
        "Content-Type": "application/json",
        "x-api-key": key,
    }


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", (text or "").lower())


def _is_valid_date(date_str: str) -> bool:
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", (date_str or "").strip()))


def _run_query(url: str, query: str, variables: dict = None) -> dict:
    if not (os.getenv("GRID_API_KEY") or "").strip():
        return {"error": "容器内未读取到 GRID_API_KEY，请检查 docker-compose.yml 中的 env_file: - .env"}
    try:
        resp = requests.post(
            url,
            headers=_get_headers(),
            json={"query": query, "variables": variables or {}},
            timeout=20,
        )
        res_json = resp.json()
        if "errors" in res_json and not res_json.get("data"):
            return {"error": json.dumps(res_json["errors"], ensure_ascii=False)}
        return res_json.get("data") or {}
    except Exception as e:
        return {"error": str(e)}


def _fetch_series(start_date: str = "", end_date: str = "", max_pages: int = 2) -> tuple[list, str, bool]:
    cache_key = f"series_pages_{start_date or 'none'}_{end_date or 'none'}_{max_pages}"
    cached = _get_cache(cache_key, ttl_seconds=600)
    if cached is not None:
        return cached, "", True

    gql = """
    query Schedule($first: Int!, $after: String, $filter: SeriesFilter, $orderBy: SeriesOrderBy!, $orderDirection: OrderDirection!) {
      allSeries(first: $first, after: $after, filter: $filter, orderBy: $orderBy, orderDirection: $orderDirection) {
        pageInfo {
          hasNextPage
          endCursor
        }
        edges {
          node {
            id
            startTimeScheduled
            tournament { name }
            teams {
              baseInfo {
                name
                nameShortened
              }
            }
          }
        }
      }
    }
    """
    series_filter: dict = {"titleIds": {"in": ["3"]}}
    time_filter = {}
    if _is_valid_date(start_date):
        time_filter["gte"] = f"{start_date.strip()}T00:00:00Z"
    if _is_valid_date(end_date):
        time_filter["lte"] = f"{end_date.strip()}T23:59:59Z"
    if time_filter:
        series_filter["startTimeScheduled"] = time_filter

    items = []
    cursor = None
    for _ in range(max_pages):
        variables = {
            "first": 50,
            "after": cursor,
            "filter": series_filter,
            "orderBy": "StartTimeScheduled",
            "orderDirection": "DESC",
        }
        data = _run_query(CENTRAL_URL, gql, variables)
        if "error" in data:
            return [], data["error"], False

        conn = data.get("allSeries") or {}
        for e in (conn.get("edges") or []):
            node = (e or {}).get("node")
            if node:
                items.append(node)

        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        cursor = page_info["endCursor"]

    if items:
        _set_cache(cache_key, items, is_final=False)
    return items, "", False


def _team_matches(keyword: str, teams_info: list[dict]) -> bool:
    kw = _norm(keyword)
    if not kw:
        return True
    kw_core = re.sub(r"(esports|gaming|team)$", "", kw) or kw
    for t in teams_info:
        full_name = _norm(t.get("name") or "")
        short_name = _norm(t.get("nameShortened") or "")
        if (
            kw in full_name
            or kw in short_name
            or (kw_core and (kw_core in full_name or kw_core in short_name))
            or (len(short_name) >= 2 and short_name in kw)
            or (len(full_name) >= 3 and full_name in kw)
        ):
            return True
    return False


_init_db()


@register("astrbot_plugin_lol", "Developer", "英雄联盟电竞赛事数据插件（全字段深度复盘版）", "2.4.0")
class LolEsportsPlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        _init_db()

    @filter.llm_tool(name="search_lol_matches")
    async def search_lol_matches(
        self,
        event: AstrMessageEvent,
        team_a: str = "",
        team_b: str = "",
        start_date: str = "",
        end_date: str = "",
        stage_keyword: str = "",
    ) -> str:
        """搜索英雄联盟职业比赛赛程并返回 Series ID。
        请利用你的电竞知识，先将用户口语/中文/简称转换为英文标准参数后再调用本工具。
        提示：如果用户找世界赛/决赛/瑞士轮等历史大赛，可以填入大致日期范围（例如 2026 世界赛填 start_date="2026-10-01", end_date="2026-11-20"）。

        Args:
            team_a(string): 第一支队伍的官方英文名核心词（例如 "Bilibili"、"Gen.G"、"T1"、"Hanwha"、"G2"、"Top Esports"），没有则留空
            team_b(string): 第二支队伍的官方英文名核心词（查询两队交手时填写），没有则留空
            start_date(string): 开始日期，格式 YYYY-MM-DD，不确定则留空
            end_date(string): 结束日期，格式 YYYY-MM-DD，不确定则留空
            stage_keyword(string): 赛事或阶段的英文关键词（如 "Worlds"、"Knockouts"、"Swiss"、"MSI"、"LCK"、"LPL"、"LEC"），没有则留空
        """
        max_pages = 3 if (start_date or end_date) else (6 if (team_a or team_b) else 1)
        nodes, err, from_cache = _fetch_series(start_date, end_date, max_pages=max_pages)
        if err:
            return f"查询 GRID 接口异常: {err}"
        if not nodes:
            return "该时间范围内没有拉取到比赛记录，请尝试放宽 start_date 和 end_date 后重试。"

        stage_kw = _norm(stage_keyword)

        def filter_nodes(use_stage: bool) -> list[str]:
            res = []
            for node in nodes:
                teams_info = [((t or {}).get("baseInfo") or {}) for t in (node.get("teams") or [])]
                tour_name = ((node.get("tournament") or {}).get("name")) or "未知赛事"
                if use_stage and stage_kw and stage_kw not in _norm(tour_name):
                    continue
                if not _team_matches(team_a, teams_info):
                    continue
                if not _team_matches(team_b, teams_info):
                    continue

                team_labels = [ti.get("name") or ti.get("nameShortened") or "TBD" for ti in teams_info]
                raw_time = node.get("startTimeScheduled") or ""
                time_str = raw_time[:10] if raw_time else "待定"
                res.append(f"【ID:{node.get('id')}】{time_str} | {tour_name} | {' vs '.join(team_labels)}")
            res.sort(key=lambda line: 1 if "GRID-TEST" in line.upper() else 0)
            return res

        matched = filter_nodes(use_stage=True)
        note = ""
        if not matched and stage_kw:
            matched = filter_nodes(use_stage=False)
            if matched:
                note = f"（未找到阶段严格包含 '{stage_keyword}' 的场次，已自动放宽阶段条件展示以下对阵）\n"

        if not matched:
            return (
                f"在当前条件下未找到匹配比赛（team_a={team_a}, team_b={team_b}, "
                f"日期={start_date}~{end_date}, stage={stage_keyword}）。"
                f"建议：若查找的是往期比赛，请填入大致日期范围后重新调用本工具。"
            )

        cache_tag = " [本地缓存]" if from_cache else " [实时拉取]"
        header = f"{note}找到以下匹配比赛（共 {len(matched)} 场，展示前 {min(len(matched), 8)} 场）{cache_tag}：\n"
        return header + "\n".join(matched[:8]) + "\n\n拿到对应比赛的 ID 后，请继续调用 get_match_detail 获取详细战报。"

    @filter.llm_tool(name="get_match_detail")
    async def get_match_detail(self, event: AstrMessageEvent, series_id: str) -> str:
        """获取指定系列赛（Series ID）的深度战报：含总比分、时长、BP禁用(Ban)、先手方、经济与经济差、一血、推塔、大小龙资源、选手中文英雄名、KDA及参团率。
        请直接照搬返回的英雄中文名、经济和参团率数字，不要自行翻译英雄名或重新心算。

        Args:
            series_id(string): 系列赛的数字 ID，例如 "3012986"
        """
        sid = str(series_id).strip()
        cache_key = f"series_state_v3_{sid}"
        from_cache = True
        state = _get_cache(cache_key, ttl_seconds=30)

        if state is None:
            from_cache = False
            gql = """
            query GetSeriesState($id: ID!) {
              seriesState(id: $id) {
                finished
                format
                duration
                teams { id name won score kills deaths }
                games {
                  sequenceNumber
                  finished
                  duration
                  draftActions {
                    sequenceNumber
                    type
                    drafter { id type }
                    draftable { id name type }
                  }
                  teams {
                    id
                    name
                    side
                    won
                    kills
                    deaths
                    money
                    netWorth
                    firstKill
                    structuresDestroyed
                    objectives {
                      type
                      completionCount
                    }
                    players {
                      name
                      kills
                      deaths
                      killAssistsGiven
                      money
                      netWorth
                      firstKill
                      structuresDestroyed
                      character { name }
                    }
                  }
                }
              }
            }
            """
            data = _run_query(STATE_URL, gql, {"id": sid})
            if "error" in data:
                return f"获取比赛详情失败: {data['error']}"
            state = data.get("seriesState")
            if state is not None:
                _set_cache(cache_key, state, is_final=bool(state.get("finished")))

        if not state:
            return f"未能获取到 ID 为 {sid} 的比赛详情（可能尚未开赛或未录入数据）。"

        champ_map = _get_champ_zh_map()

        teams = state.get("teams") or []
        t1_name = teams[0].get("name", "队伍1") if len(teams) > 0 else "队伍1"
        t1_score = teams[0].get("score", 0) if len(teams) > 0 else 0
        t2_name = teams[1].get("name", "队伍2") if len(teams) > 1 else "队伍2"
        t2_score = teams[1].get("score", 0) if len(teams) > 1 else 0
        series_dur = _fmt_duration(state.get("duration"))
        cache_tag = "[本地缓存]" if from_cache else "[实时拉取]"

        lines = [
            f"系列赛总比分：{t1_name} {t1_score} : {t2_score} {t2_name} ｜ 赛制：{state.get('format') or '-'} ｜ 总时长：{series_dur} {cache_tag}",
            "━━━━━━━━━━━━━━━",
        ]

        for g in (state.get("games") or []):
            seq = g.get("sequenceNumber", 1)
            g_dur = _fmt_duration(g.get("duration"))
            drafts = sorted(
                g.get("draftActions") or [],
                key=lambda x: int(x.get("sequenceNumber") or 999),
            )
            first_drafter_id = str((drafts[0].get("drafter") or {}).get("id") or "") if drafts else ""

            bans_by_team: dict[str, list[str]] = {}
            for act in drafts:
                if (act.get("type") or "").lower() == "ban":
                    tid = str((act.get("drafter") or {}).get("id") or "")
                    cname = (act.get("draftable") or {}).get("name")
                    bans_by_team.setdefault(tid, []).append(_champ_label(cname, champ_map))

            g_teams = list(g.get("teams") or [])
            g_teams.sort(key=lambda t: 0 if (t.get("side") or "").lower() == "blue" else 1)

            header_score = ""
            if len(g_teams) >= 2:
                gt0, gt1 = g_teams[0], g_teams[1]
                k0, k1 = int(gt0.get("kills") or 0), int(gt1.get("kills") or 0)
                nw0 = int(gt0.get("netWorth") or gt0.get("money") or 0)
                nw1 = int(gt1.get("netWorth") or gt1.get("money") or 0)
                diff = nw0 - nw1
                diff_str = f"{gt0.get('name')} 领先 {_fmt_gold(abs(diff))}" if diff > 0 else (
                    f"{gt1.get('name')} 领先 {_fmt_gold(abs(diff))}" if diff < 0 else "经济持平"
                )
                header_score = f"人头 {k0}:{k1} ｜ 经济差：{diff_str}"

            lines.append(f"第 {seq} 局（时长 {g_dur}）{header_score}")

            for gt in g_teams:
                tid = str(gt.get("id") or "")
                won_tag = "【胜】" if gt.get("won") else "【负】"
                side_val = (gt.get("side") or "").lower()
                side_icon = "🔵蓝方" if side_val == "blue" else "🔴红方"
                pick_order = "先手" if (first_drafter_id and tid == first_drafter_id) else "后手"
                team_kills = int(gt.get("kills") or 0)
                team_gold = _fmt_gold(gt.get("netWorth") or gt.get("money"))
                towers = gt.get("structuresDestroyed")
                fb_tag = " ｜ 拿到一血" if gt.get("firstKill") else ""
                obj_str = _fmt_objectives(gt.get("objectives") or [])

                lines.append(
                    f"{side_icon}({pick_order}) {gt.get('name', '战队')} {won_tag}"
                    f"｜ 击杀 {team_kills} ｜ 经济 {team_gold} ｜ 推塔 {towers if towers is not None else '-'}{fb_tag}"
                )
                lines.append(f"  资源目标：{obj_str}")
                bans = bans_by_team.get(tid) or []
                if bans:
                    lines.append(f"  BAN 禁用：{' / '.join(bans)}")

                for p in (gt.get("players") or []):
                    en_champ = ((p.get("character") or {}).get("name")) or "待定"
                    c_label = _champ_label(en_champ, champ_map)
                    k = int(p.get("kills") or 0)
                    d = int(p.get("deaths") or 0)
                    a = int(p.get("killAssistsGiven") or 0)
                    kp_str = f"{((k + a) / team_kills * 100):.1f}%" if team_kills > 0 else "0.0%"
                    p_gold = _fmt_gold(p.get("netWorth") or p.get("money"))
                    p_towers = p.get("structuresDestroyed")
                    p_fb = " [一血]" if p.get("firstKill") else ""
                    lines.append(
                        f"  • {p.get('name', '选手')} ｜ {c_label} ｜ {k}/{d}/{a} ｜ 参团 {kp_str} ｜ 经济 {p_gold} ｜ 拆塔 {p_towers if p_towers is not None else '-'}{p_fb}"
                    )
            lines.append("━━━━━━━━━━━━━━━")

        return "\n".join(lines)

    @filter.command("lol")
    async def lol_cmd(self, event: AstrMessageEvent, keyword: str = ""):
        """手动指令快速查近期赛程，格式：/lol [战队英文或缩写]"""
        res = await self.search_lol_matches(event, team_a=keyword)
        yield event.plain_result(res)

    @filter.command("lol_refresh")
    async def lol_refresh_cmd(self, event: AstrMessageEvent):
        """手动清空赛程缓存，下次查询时重新拉取最新数据"""
        _clear_schedule_cache()
        yield event.plain_result("已清空赛程缓存！下次查询将会从官方重新拉取最新赛程。")