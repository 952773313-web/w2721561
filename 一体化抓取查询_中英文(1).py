"""
一体化脚本：
1) 先抓取 TikTok LIVE room 接口并清洗到 接口_clean.csv（回车后自动点「进入直播间」链接）
2) 再读取 接口_clean.csv 的“用户名(uniqueId)”列，到 LIVE Backstage 批量查询并输出 invite_check_result.csv
   阶段2 在远程指纹浏览器中仅用鼠标轨迹+键盘输入模拟人工操作；不使用 page.evaluate / add_init_script 等页面注入脚本。

运行前建议:
pip install playwright playwright-stealth PyQt5 requests
playwright install

默认启动图形界面；命令行原流程请加参数: python 一体化抓取查询_中英文.py --cli
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, List

import requests
from playwright.async_api import async_playwright
from playwright.sync_api import Locator, Page, sync_playwright


# -------------------- 路径与常量 --------------------
def _app_dir() -> Path:
    # When packaged by PyInstaller (--onefile/--onedir), __file__ points into the bundle/temp.
    # We want outputs (csv/json) to appear next to the executable for a true "single exe" deliverable.
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT_DIR = _app_dir()

# 抓取阶段
TIKTOK_LIVE_URL = "https://www.tiktok.com/live"
ROOM_API_PATTERN = re.compile(r"https://www\.tiktok\.com/api-live/user/room(?:\?.*)?$")
NEXT_BTN_PATH_D = "m24 28.75 13.67-13.67a1 1 0 0 1 1.41 0l1.84 1.84a1 1 0 0 1 0 1.41L24.71 34.54a1 1 0 0 1-1.42 0L7.1 18.34a1 1 0 0 1 0-1.42l1.83-1.84a1 1 0 0 1 1.41 0L24 28.75Z"
RAW_JSON_PATH = ROOT_DIR / "接口.json"
CLEAN_CSV_PATH = ROOT_DIR / "接口_clean.csv"
COOKIE_JSON_PATH = ROOT_DIR / "cookies.json"

# 查询阶段
BACKSTAGE_URL = "https://live-backstage.tiktok.com/portal/anchor/relation"
QUERY_RESULT_CSV_PATH = ROOT_DIR / "invite_check_result.csv"
INVITABLE_RESULT_CSV_PATH = ROOT_DIR / "invite_qualified_result.csv"
CHECK_STATUS_COL = "检查状态(query_status)"
LOGIN_EMAIL = "jurja6500@outlook.com"
LOGIN_PASSWORD = "fdcfdc123."
BATCH_SIZE = 29
BLOCKED_URL_KEYWORDS = [
    "/consent/api/",
    "google.com",
    "doubleclick.net",
    "google-analytics.com",
    "analytics-ipv6.tiktokw.us",
    "sw_iframe.html",
]

# 指纹浏览器本地 API
LOCAL_API_BASE = "http://localhost:50213"
SHOP_LIST_API = f"{LOCAL_API_BASE}/api/v2/userapi/user/shopseriallist"
BROWSER_START_API = f"{LOCAL_API_BASE}/api/v2/browser/start"


def _post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    resp = requests.post(url, json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(f"接口返回不是 JSON 对象: {url}")
    return data


def _fetch_env_list() -> list[dict[str, Any]]:
    result = _post_json(SHOP_LIST_API, {"groupId": "", "accountName": ""})
    if result.get("code") != 0:
        raise RuntimeError(f"获取环境列表失败: code={result.get('code')} msg={result.get('msg')}")
    env_list = ((result.get("data") or {}).get("list")) or []
    return [x for x in env_list if isinstance(x, dict)]


def _choose_env(env_list: list[dict[str, Any]]) -> dict[str, Any]:
    if not env_list:
        raise RuntimeError("环境列表为空，请先在本地客户端创建环境。")

    print("\n可用环境列表:")
    for idx, item in enumerate(env_list, start=1):
        print(
            f"{idx:>2}. serial={item.get('serial', '')} | 名称={item.get('accountName', '')} "
            f"| shopId={item.get('shopId', '')} | groupId={item.get('groupId', '')}"
        )

    while True:
        raw = input("\n请输入要启动的环境序号(如 1): ").strip()
        if not raw.isdigit():
            print("输入无效，请输入数字。")
            continue
        n = int(raw)
        if 1 <= n <= len(env_list):
            return env_list[n - 1]
        print(f"超出范围，请输入 1 ~ {len(env_list)}。")


def _start_fingerprint_browser(account_id: str) -> str:
    result = _post_json(
        BROWSER_START_API,
        {
            "account_id": account_id,
            "append_cmd": "",
            "headless": "0",
        },
    )
    if result.get("code") != 0:
        raise RuntimeError(f"启动环境失败: code={result.get('code')} msg={result.get('msg')}")
    ws = ((result.get("data") or {}).get("ws") or {}).get("puppeteer", "")
    if not ws:
        raise RuntimeError(f"未获取到 ws.puppeteer: {json.dumps(result, ensure_ascii=False)}")
    return str(ws)


# -------------------- 抓取+清洗 --------------------
def _pick_browser_channel() -> str | None:
    if sys.platform == "win32":
        return "msedge"
    if sys.platform == "darwin":
        return "chrome"
    return "chrome"


def _get(obj: Any, path: str, default: Any = "") -> Any:
    cur = obj
    for part in path.split("."):
        if cur is None:
            return default
        if isinstance(cur, dict):
            if part not in cur:
                return default
            cur = cur.get(part)
            continue
        if isinstance(cur, list):
            try:
                idx = int(part)
            except ValueError:
                return default
            if idx < 0 or idx >= len(cur):
                return default
            cur = cur[idx]
            continue
        return default
    return default if cur is None else cur


def _json_loads_maybe(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return {}
    s = value.strip()
    if not s:
        return {}
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return {}


def _dump_json_compact(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        return str(value)


def _num_str(v: Any, default: int = 0) -> str:
    if v is None or v == "":
        return str(default)
    try:
        return str(int(v))
    except (TypeError, ValueError):
        return str(v)


def _capture_table_fields_from_room(room_json: dict[str, Any]) -> dict[str, str]:
    """阶段1 表格列：与 UI 字段说明一致。"""
    display_id = str(_get(room_json, "data.user.uniqueId", "") or "").strip()
    follower_count = _num_str(_get(room_json, "data.stats.followerCount", ""), 0)
    following_count = _num_str(_get(room_json, "data.stats.followingCount", ""), 0)
    user_count: Any = _get(room_json, "data.liveRoom.liveRoomStats.userCount", "")
    if user_count is None or user_count == "":
        h264 = _json_loads_maybe(_get(room_json, "data.liveRoom.streamData.pull_data.stream_data", ""))
        user_count = _get(h264, "common.user_count", "")
    if user_count is None or user_count == "":
        h265 = _json_loads_maybe(_get(room_json, "data.liveRoom.hevcStreamData.pull_data.stream_data", ""))
        user_count = _get(h265, "common.user_count", "")
    user_count_s = _num_str(user_count, 0)
    anchor_id = str(_get(room_json, "data.user.id", "") or "").strip()
    room_id = str(_get(room_json, "data.user.roomId", "") or "").strip()
    avatar = str(
        _get(room_json, "data.user.avatarMedium", "")
        or _get(room_json, "data.user.avatarLarger", "")
        or _get(room_json, "data.user.avatarThumb", "")
        or ""
    ).strip()
    title = str(_get(room_json, "data.liveRoom.title", "") or "").strip()
    collection_time = time.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "display_id": display_id,
        "follower_count": follower_count,
        "user_count": user_count_s,
        "following_count": following_count,
        "anchor_id": anchor_id,
        "room_id": room_id,
        "avatar": avatar,
        "title": title,
        "collection_time": collection_time,
        "query_status": "",
    }


def _extract_stream_columns(stream_data_obj: Any, prefix: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    common = _get(stream_data_obj, "common", default={})
    out[f"{prefix}.common.session_id"] = _get(common, "session_id")
    out[f"{prefix}.common.room_id"] = _get(common, "room_id")
    out[f"{prefix}.common.rule_ids"] = _get(common, "rule_ids")
    out[f"{prefix}.common.user_count"] = _get(common, "user_count")
    out[f"{prefix}.common.peer_anchor_level"] = _get(common, "peer_anchor_level")

    data = _get(stream_data_obj, "data", default={})
    if not isinstance(data, dict):
        return out

    for q in ("origin", "hd", "sd", "ld", "ao"):
        main = _get(data, f"{q}.main", default={})
        out[f"{prefix}.data.{q}.main.flv"] = _get(main, "flv")
        sdk_params_obj = _json_loads_maybe(_get(main, "sdk_params"))
        out[f"{prefix}.data.{q}.sdk_params.VCodec"] = _get(sdk_params_obj, "VCodec")
        out[f"{prefix}.data.{q}.sdk_params.resolution"] = _get(sdk_params_obj, "resolution")

    extra_keys = [k for k in data.keys() if k not in {"origin", "hd", "sd", "ld", "ao"}]
    if extra_keys:
        summary: dict[str, Any] = {}
        for k in extra_keys:
            main = _get(data, f"{k}.main", default={})
            summary[k] = {
                "flv": _get(main, "flv"),
                "sdk_params": _json_loads_maybe(_get(main, "sdk_params")),
            }
        out[f"{prefix}.data.extra_qualities"] = _dump_json_compact(summary)
    else:
        out[f"{prefix}.data.extra_qualities"] = ""
    return out


def _zh_header_for(col: str) -> str:
    core_map = {
        "extra.id": "请求唯一ID(traceId)",
        "statusCode": "状态码(statusCode)",
        "data.user.id": "用户ID",
        "data.user.nickname": "昵称",
        "data.user.secUid": "加密用户ID(secUid)",
        "data.user.secret": "是否私密账号(secret)",
        "data.user.uniqueId": "用户名(uniqueId)",
        "data.user.verified": "是否认证(verified)",
        "data.user.roomId": "当前直播间ID(roomId)",
        "data.user.signature": "用户简介(signature)",
        "data.user.status": "用户状态(status)",
        "data.user.followStatus": "是否关注(followStatus)",
        "data.stats.followingCount": "关注数(followingCount)",
        "data.stats.followerCount": "粉丝数(followerCount)",
        "data.liveRoom.coverUrl": "直播间-封面URL",
        "data.liveRoom.squareCoverImg": "直播间-方形封面",
        "data.liveRoom.title": "直播间-标题",
        "data.liveRoom.startTime": "直播间-开播时间(时间戳)",
        "data.liveRoom.status": "直播间-状态",
        "data.liveRoom.streamId": "直播间-流ID",
    }
    if col in core_map:
        return core_map[col]
    if col.startswith("streamData."):
        return "H264-" + col.replace("streamData.", "")
    if col.startswith("hevcStreamData."):
        return "H265-" + col.replace("hevcStreamData.", "")
    return col


def _build_columns() -> list[str]:
    base_columns = [
        "extra.id",
        "statusCode",
        "data.user.id",
        "data.user.nickname",
        "data.user.secUid",
        "data.user.secret",
        "data.user.uniqueId",
        "data.user.verified",
        "data.user.roomId",
        "data.user.signature",
        "data.user.status",
        "data.user.followStatus",
        "data.stats.followingCount",
        "data.stats.followerCount",
        "data.liveRoom.coverUrl",
        "data.liveRoom.squareCoverImg",
        "data.liveRoom.title",
        "data.liveRoom.startTime",
        "data.liveRoom.status",
        "data.liveRoom.streamId",
    ]
    stream_columns: list[str] = []
    for prefix in ("streamData", "hevcStreamData"):
        stream_columns.extend(
            [
                f"{prefix}.common.session_id",
                f"{prefix}.common.room_id",
                f"{prefix}.common.rule_ids",
                f"{prefix}.common.user_count",
                f"{prefix}.common.peer_anchor_level",
                f"{prefix}.data.origin.main.flv",
                f"{prefix}.data.hd.main.flv",
                f"{prefix}.data.sd.main.flv",
                f"{prefix}.data.ld.main.flv",
                f"{prefix}.data.ao.main.flv",
                f"{prefix}.data.origin.sdk_params.VCodec",
                f"{prefix}.data.hd.sdk_params.VCodec",
                f"{prefix}.data.sd.sdk_params.VCodec",
                f"{prefix}.data.ld.sdk_params.VCodec",
                f"{prefix}.data.origin.sdk_params.resolution",
                f"{prefix}.data.hd.sdk_params.resolution",
                f"{prefix}.data.sd.sdk_params.resolution",
                f"{prefix}.data.ld.sdk_params.resolution",
                f"{prefix}.data.extra_qualities",
            ]
        )
    return base_columns + stream_columns


async def _save_and_clean(records: list[dict[str, Any]], *, on_log: Callable[[str], None] | None = None) -> None:
    log = on_log or (lambda s: print(s, flush=True))
    RAW_JSON_PATH.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    columns = _build_columns()
    zh_columns = [_zh_header_for(c) for c in columns]
    zh_to_en = {_zh_header_for(c): c for c in columns}
    rows: list[dict[str, Any]] = []

    for rec in records:
        row: dict[str, Any] = {}
        for col in columns:
            row[col] = _get(rec, col, default="")
        h264 = _json_loads_maybe(_get(rec, "data.liveRoom.streamData.pull_data.stream_data", default=""))
        h265 = _json_loads_maybe(_get(rec, "data.liveRoom.hevcStreamData.pull_data.stream_data", default=""))
        row.update(_extract_stream_columns(h264, "streamData"))
        row.update(_extract_stream_columns(h265, "hevcStreamData"))
        rows.append(row)

    # 需求：阶段1 采集结果保存到同一个 CSV 中，后续运行/循环写入用“新增/追加”方式增加数据。
    # 这里用“roomId -> uniqueId -> extra.id”作为去重键，只追加新增记录，避免每次覆盖或重复刷入。
    def _row_key(r: dict[str, Any]) -> str:
        room_id = str(r.get("data.user.roomId", "") or "").strip()
        if room_id:
            return f"room:{room_id}"
        uid = str(r.get("data.user.uniqueId", "") or "").strip().lower()
        if uid:
            return f"user:{uid}"
        extra_id = str(r.get("extra.id", "") or "").strip()
        if extra_id:
            return f"trace:{extra_id}"
        return ""

    existing_keys: set[str] = set()
    existing_header: list[str] | None = None
    if CLEAN_CSV_PATH.exists():
        try:
            with CLEAN_CSV_PATH.open("r", encoding="utf-8-sig", newline="") as rf:
                reader = csv.reader(rf)
                header = next(reader, None)
                if header:
                    existing_header = list(header)
                    # 阶段1/2 统一列顺序：用户名第1列、检查状态第2列（两列相邻）
                    # 注意：阶段2会重写文件以完成回填，这里主要保证阶段1追加写入时与现有表头对齐。
                    if "用户名(uniqueId)" in existing_header:
                        uid_i = existing_header.index("用户名(uniqueId)")
                        # 确保检查状态列存在，并尽量放到用户名后面
                        if CHECK_STATUS_COL not in existing_header:
                            existing_header.insert(uid_i + 1, CHECK_STATUS_COL)
                        else:
                            st_i = existing_header.index(CHECK_STATUS_COL)
                            if st_i != uid_i + 1:
                                existing_header.pop(st_i)
                                uid_i = existing_header.index("用户名(uniqueId)")
                                existing_header.insert(uid_i + 1, CHECK_STATUS_COL)
                        # 尽量把用户名移到最前，检查状态到第二列（不重写旧数据，只保证后续写入列对齐）
                        uid_i = existing_header.index("用户名(uniqueId)")
                        if uid_i != 0:
                            existing_header.pop(uid_i)
                            existing_header.insert(0, "用户名(uniqueId)")
                            if CHECK_STATUS_COL in existing_header:
                                existing_header.remove(CHECK_STATUS_COL)
                            existing_header.insert(1, CHECK_STATUS_COL)
                    # 兼容中文表头（由 zh_columns 写入），按优先级尝试取到关键列
                    candidates = [
                        "当前直播间ID(roomId)",
                        "用户名(uniqueId)",
                        "extra.id",
                    ]
                    idxs: list[int] = [header.index(c) for c in candidates if c in header]
                    for row in reader:
                        if not row:
                            continue
                        key = ""
                        for i in idxs:
                            if i < len(row) and str(row[i]).strip():
                                v = str(row[i]).strip()
                                if header[i] == "当前直播间ID(roomId)":
                                    key = f"room:{v}"
                                elif header[i] == "用户名(uniqueId)":
                                    key = f"user:{v.lower()}"
                                else:
                                    key = f"trace:{v}"
                                break
                        if key:
                            existing_keys.add(key)
        except Exception:
            # 读取历史文件失败时，不阻断抓取；继续以追加方式写入（可能会产生少量重复）
            existing_keys = set()
            existing_header = None

    to_append = [r for r in rows if (k := _row_key(r)) and k not in existing_keys]

    write_header = not CLEAN_CSV_PATH.exists()
    mode = "a" if not write_header else "w"
    with CLEAN_CSV_PATH.open(mode, encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        # 阶段1 输出列顺序统一：用户名第1列、检查状态第2列
        if write_header:
            base_header = [h for h in zh_columns if h != "用户名(uniqueId)"]
            header_to_use = ["用户名(uniqueId)", CHECK_STATUS_COL] + base_header
            writer.writerow(header_to_use)
        else:
            header_to_use = (existing_header or (["用户名(uniqueId)", CHECK_STATUS_COL] + [h for h in zh_columns if h != "用户名(uniqueId)"]))

        for r in to_append:
            out_row: list[Any] = []
            for h in header_to_use:
                if h == CHECK_STATUS_COL:
                    out_row.append("")
                    continue
                en = zh_to_en.get(h, "")
                out_row.append(r.get(en, "") if en else "")
            writer.writerow(out_row)

    if write_header:
        log(f"[阶段1] 已创建清洗结果并写入: {CLEAN_CSV_PATH.name} (新增 {len(to_append)} 条)")
    else:
        log(f"[阶段1] 已追加清洗结果: {CLEAN_CSV_PATH.name} (新增 {len(to_append)} 条，累计文件持续增长)")


async def _click_next_live(page) -> bool:
    js = """
    (targetD) => {
      const normalize = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
      const target = normalize(targetD);
      const paths = Array.from(document.querySelectorAll('div[aria-haspopup="dialog"] svg path'));
      for (const p of paths) {
        if (normalize(p.getAttribute('d')) === target) {
          const btn = p.closest('div[aria-haspopup="dialog"]');
          if (btn) { btn.click(); return true; }
        }
      }
      return false;
    }
    """
    return bool(await page.evaluate(js, NEXT_BTN_PATH_D))


async def _click_enter_live_room(page, *, on_log: Callable[[str], None] | None = None) -> bool:
    """
    阶段1：用户按回车后，点击推荐卡片上的「进入直播间」链接。
    对应结构为 a[href 含 /@ 与 /live]；
    英文文案 Click to watch LIVE，简体中文常见为「点击以观看直播」；
    不依赖 tiktok-* 等易变 class，仅用 href 子串 + 文案（中英文）。
    """
    log = on_log or (lambda s: print(s, flush=True))
    loc = (
        page.locator('a[href*="/@"][href*="/live"]:has-text("Click to watch LIVE")')
        .or_(page.locator('a[href*="/@"][href*="/live"]:has-text("点击以观看直播")'))
        .or_(page.locator('a[href*="/@"][href*="/live"]:has-text("观看直播")'))
        .or_(page.locator('a[href*="/@"][href*="/live"]:has-text("进入直播间")'))
        .or_(page.locator('a[href*="/@"][href*="/live"]:has-text("点击进入直播间")'))
        .or_(page.locator('a[href*="/@"][href*="/live"]:has-text("看直播")'))
    )
    try:
        target = loc.first
        await target.wait_for(state="visible", timeout=20000)
        await target.scroll_into_view_if_needed()
        await asyncio.sleep(random.uniform(0.25, 0.55))
        await target.click(delay=random.randint(45, 130))
        log("[阶段1] 已点击进入直播间。")
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=90000)
        except Exception:
            pass
        await asyncio.sleep(random.uniform(0.4, 0.9))
        return True
    except Exception as exc:
        log(f"[阶段1] 未找到或未点击「进入直播间」（可能已在直播页或无推荐卡片）: {exc}")
        return False


def _load_cookies_from_file() -> list[dict[str, Any]]:
    if not COOKIE_JSON_PATH.exists():
        return []
    try:
        data = json.loads(COOKIE_JSON_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict) and x.get("name") and x.get("value")]


async def _save_cookies_once(context, *, on_log: Callable[[str], None] | None = None) -> None:
    log = on_log or (lambda s: print(s, flush=True))
    try:
        cookies = await context.cookies()
        COOKIE_JSON_PATH.write_text(json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"[阶段1] Cookie 已更新: {COOKIE_JSON_PATH.name} ({len(cookies)} 条)")
    except Exception as exc:
        log(f"[阶段1] 保存 Cookie 失败: {exc}")


async def run_capture_and_clean(
    capture_count: int,
    ws_endpoint: str,
    *,
    start_event: asyncio.Event | None = None,
    stop_event: asyncio.Event | None = None,
    on_log: Callable[[str], None] | None = None,
    on_room: Callable[[dict[str, Any], int], None] | None = None,
) -> None:
    log = on_log or (lambda s: print(s, flush=True))
    response_queue: asyncio.Queue = asyncio.Queue()
    seen_trace_ids: set[str] = set()

    def _dedup_key(room_json: dict[str, Any]) -> str:
        # Prefer room_id (stable within a live room), fallback to display_id (uniqueId).
        room_id = str(_get(room_json, "data.user.roomId", "") or "").strip()
        if room_id:
            return f"room:{room_id}"
        display_id = str(_get(room_json, "data.user.uniqueId", "") or "").strip()
        if display_id:
            return f"user:{display_id.lower()}"
        # Worst-case fallback: treat it as unique so we don't accidentally drop data.
        return f"trace:{str(((room_json.get('extra') or {}).get('id') or '')).strip()}"

    # Keep only latest record per (room_id or display_id).
    latest_by_key: dict[str, dict[str, Any]] = {}
    key_order: list[str] = []
    total_captured_events = 0

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(ws_endpoint)
        contexts = browser.contexts
        context = contexts[0] if contexts else await browser.new_context()
        local_cookies = _load_cookies_from_file()
        if local_cookies:
            try:
                await context.add_cookies(local_cookies)
            except Exception:
                pass

        page = await context.new_page()

        async def on_response(resp) -> None:
            if not ROOM_API_PATTERN.search(resp.url):
                return
            try:
                body = await resp.json()
            except Exception:
                return
            if not isinstance(body, dict):
                return
            trace_id = str(((body.get("extra") or {}).get("id") or "")).strip()
            if trace_id and trace_id in seen_trace_ids:
                return
            if trace_id:
                seen_trace_ids.add(trace_id)
            await response_queue.put(body)

        page.on("response", lambda r: asyncio.create_task(on_response(r)))
        await page.goto(TIKTOK_LIVE_URL, wait_until="domcontentloaded")

        if start_event is not None:
            log("[阶段1] TikTok LIVE 已打开，请在界面点击「开始阶段1」后将进入直播间并抓取。")
            while not start_event.is_set():
                if stop_event and stop_event.is_set():
                    log("[阶段1] 已取消（停止）。")
                    try:
                        await browser.close()
                    except Exception:
                        pass
                    return
                await asyncio.sleep(0.12)
            if stop_event and stop_event.is_set():
                try:
                    await browser.close()
                except Exception:
                    pass
                return
        else:
            await asyncio.to_thread(input, "[阶段1] 页面已加载，按回车开始自动抓取...\n")

        await _click_enter_live_room(page, on_log=log)

        while len(latest_by_key) < capture_count:
            if stop_event and stop_event.is_set():
                log("[阶段1] 收到停止信号，结束抓取。")
                break
            try:
                room_json = await asyncio.wait_for(response_queue.get(), timeout=45)
            except asyncio.TimeoutError:
                log("[阶段1] 45 秒未捕获到 room 接口响应，请确认页面在直播流中。")
                if stop_event and stop_event.is_set():
                    break
                clicked = await _click_next_live(page)
                if clicked:
                    log("[阶段1] 已尝试切换到下一个直播。")
                continue

            total_captured_events += 1
            k = _dedup_key(room_json)
            is_update = k in latest_by_key
            latest_by_key[k] = room_json
            if is_update:
                # Move key to the end so "latest" stays visually at bottom and export keeps recent last.
                try:
                    key_order.remove(k)
                except ValueError:
                    pass
            key_order.append(k)
            deduped_records = [latest_by_key[x] for x in key_order if x in latest_by_key]

            log(
                f"[阶段1] 已捕获事件 {total_captured_events} 次，去重后 {len(latest_by_key)}/{capture_count}"
                + ("（更新已有主播/房间）" if is_update else "")
            )
            await _save_and_clean(deduped_records, on_log=log)
            if callable(on_room):
                try:
                    on_room(room_json, len(latest_by_key))
                except Exception:
                    pass
            wait_sec = random.uniform(2, 4)
            if stop_event:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
                    log("[阶段1] 收到停止信号，结束抓取。")
                    break
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(wait_sec)
            if stop_event and stop_event.is_set():
                break
            _ = await _click_next_live(page)

        final_records = [latest_by_key[x] for x in key_order if x in latest_by_key]
        await _save_and_clean(final_records, on_log=log)
        await _save_cookies_once(context, on_log=log)
        try:
            await browser.close()
        except Exception:
            pass


# -------------------- 后台查询 --------------------
def load_usernames(csv_path: Path) -> List[str]:
    if not csv_path.exists():
        raise FileNotFoundError(f"未找到输入文件: {csv_path}")
    def _looks_like_secuid(v: str) -> bool:
        s = (v or "").strip()
        if not s:
            return False
        # TikTok secUid commonly starts with this prefix.
        if s.startswith("MS4wLjAB"):
            return True
        # Very long url-safe token-like strings are usually not uniqueId.
        if len(s) >= 60 and re.fullmatch(r"[A-Za-z0-9_\-\.=]+", s):
            return True
        return False

    def _looks_like_uniqueid(v: str) -> bool:
        s = (v or "").strip()
        if not s:
            return False
        if _looks_like_secuid(s):
            return False
        if len(s) > 40:
            return False
        return bool(re.fullmatch(r"@?[A-Za-z0-9._\-]+", s))

    usernames: List[str] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"{csv_path.name} 表头为空，无法读取用户名列。")
        # 阶段2 只允许读取「用户名(uniqueId)」列，避免误用 secUid/昵称 等字段。
        target_col = ""
        for h in reader.fieldnames:
            if str(h or "").strip().lower() == "用户名(uniqueid)":
                target_col = str(h or "")
                break
        if not target_col:
            raise ValueError(
                f"{csv_path.name} 中未找到列名 '用户名(uniqueId)'。可用表头: {', '.join([str(h or '') for h in reader.fieldnames])}"
            )
        for row in reader:
            username = (row.get(target_col) or "").strip()
            # 兜底：若该行“用户名”值疑似 secUid（历史错位数据），尝试从同一行恢复 uniqueId。
            if _looks_like_secuid(username):
                fallback = ""
                for key in ("请求唯一ID(traceId)", "昵称", "display_id", "nickname"):
                    cand = (row.get(key) or "").strip()
                    if _looks_like_uniqueid(cand):
                        fallback = cand
                        break
                if fallback:
                    username = fallback
            if username:
                usernames.append(username)
    return usernames


def chunk_items(items: List[str], size: int) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _load_existing_display_ids(csv_path: Path) -> set[str]:
    """读取 invite_check_result.csv 的 display_id 列，作为阶段2的“已处理去重集合”."""
    if not csv_path.exists():
        return set()
    out: set[str] = set()
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                return set()
            did_col = ""
            for h in reader.fieldnames:
                if str(h or "").strip().lower() == "display_id":
                    did_col = str(h or "")
                    break
            if not did_col:
                return set()
            for row in reader:
                did = str((row.get(did_col) or "")).strip().lower()
                if did:
                    out.add(did)
    except Exception:
        return set()
    return out


def _rand_ms(lo: int, hi: int) -> int:
    return random.randint(lo, hi)


def _human_pause(page: Page, lo: int = 80, hi: int = 320) -> None:
    page.wait_for_timeout(_rand_ms(lo, hi))


def _human_click_locator(page: Page, locator: Locator) -> None:
    """阶段2：用真实鼠标轨迹 + 点击模拟人工操作（不使用 page.evaluate / 注入脚本）。"""
    target = locator.first
    target.wait_for(state="visible", timeout=60000)
    try:
        target.scroll_into_view_if_needed(timeout=10000)
    except Exception:
        pass
    _human_pause(page, 60, 180)
    box = target.bounding_box()
    if box and box.get("width", 0) > 1 and box.get("height", 0) > 1:
        x = box["x"] + box["width"] * random.uniform(0.2, 0.8)
        y = box["y"] + box["height"] * random.uniform(0.25, 0.75)
        page.mouse.move(x, y, steps=random.randint(6, 18))
        _human_pause(page, 40, 120)
        page.mouse.click(x, y, delay=_rand_ms(35, 120))
    else:
        target.click(delay=_rand_ms(35, 120))


def _human_type_text(page: Page, locator: Locator, text: str) -> None:
    """先聚焦再逐字键入，模拟人工输入。"""
    _human_click_locator(page, locator)
    _human_pause(page, 100, 220)
    page.keyboard.press("Control+A")
    _human_pause(page, 30, 80)
    page.keyboard.press("Backspace")
    for ch in text:
        page.keyboard.type(ch, delay=_rand_ms(20, 95))


def _human_type_multiline(page: Page, locator: Locator, text: str) -> None:
    _human_click_locator(page, locator)
    _human_pause(page, 120, 280)
    page.keyboard.press("Control+A")
    _human_pause(page, 40, 100)
    page.keyboard.press("Backspace")
    for ch in text:
        if ch == "\n":
            page.keyboard.press("Enter")
            _human_pause(page, 40, 120)
        else:
            page.keyboard.type(ch, delay=_rand_ms(15, 75))


def setup_request_filters(page: Page) -> None:
    def _route_handler(route) -> None:
        req_url = route.request.url.lower()
        if any(keyword in req_url for keyword in BLOCKED_URL_KEYWORDS):
            route.abort()
            return
        route.continue_()

    page.route("**/*", _route_handler)


def wait_until_page_ready(page: Page) -> None:
    page.wait_for_load_state("domcontentloaded", timeout=120000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    # 中英文：顶栏 / 头像 / 侧栏「登录」/ 英文 Log in
    page.locator(
        "header#header, "
        "div.user-Kp6hJs, "
        "button[data-id='login'], "
        "button:has-text('Log in')"
    ).first.wait_for(state="visible", timeout=30000)


def is_logged_in(page: Page) -> bool:
    header_avatar = page.locator("header#header div.headerContent-sKaXHe div.user-Kp6hJs")
    if header_avatar.count() > 0 and header_avatar.first.is_visible():
        return True
    avatar = page.locator("div.user-Kp6hJs")
    if avatar.count() > 0 and avatar.first.is_visible():
        return True
    # 侧栏底部「登录」或顶部英文 Log in 可见则视为未登录
    cn_login = page.locator("div.semi-navigation-footer button[data-id='login']").first
    if cn_login.count() > 0 and cn_login.is_visible():
        return False
    en_login = page.locator("button:has-text('Log in')").first
    if en_login.count() > 0 and en_login.is_visible():
        return False
    return False


def click_login_and_signin(page: Page) -> None:
    cn = page.locator("div.semi-navigation-footer button[data-id='login']")
    en = page.locator("button:has-text('Log in')")
    fallback = page.locator("button[data-id='login']")
    if cn.count() > 0 and cn.first.is_visible():
        _human_click_locator(page, cn)
    elif en.count() > 0 and en.first.is_visible():
        _human_click_locator(page, en)
    else:
        _human_click_locator(page, fallback)
    dialog = page.locator("div[role='dialog'][aria-modal='true']")
    dialog.first.wait_for(state="visible", timeout=30000)
    _human_pause(page, 200, 450)
    _human_type_text(page, dialog.locator("input#email"), LOGIN_EMAIL)
    _human_pause(page, 150, 400)
    _human_type_text(page, dialog.locator("input#password"), LOGIN_PASSWORD)
    _human_pause(page, 200, 500)
    _human_click_locator(page, dialog.locator("button[data-id='login-primary-button']"))


def _invite_host_button_locator(page: Page) -> Locator:
    """关系管理页「邀请主播 / Invite creators」按钮（中英文同一套 data-e2e / data-id）。"""
    return page.locator("button[data-e2e-tag='host_manageRelationship_addHostBtn']").or_(
        page.locator("button[data-id='add-host']")
    )


def _is_invite_host_button_visible(page: Page, *, timeout_ms: int = 10000) -> bool:
    try:
        _invite_host_button_locator(page).first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


def _open_invite_host_dialog(page: Page) -> None:
    """已确认存在邀请按钮时，点击并等待批量查询输入框。"""
    add_host = _invite_host_button_locator(page)
    add_host.first.wait_for(state="visible", timeout=60000)
    _human_click_locator(page, add_host)
    page.locator("textarea[data-testid='inviteHostTextArea']").first.wait_for(state="visible", timeout=30000)


def goto_manage_relationship(page: Page, *, on_log: Callable[[str], None] | None = None) -> None:
    log = on_log or (lambda s: print(s, flush=True))
    invite_detect_ms = 12000
    # 英文 Creators / 中文「主播」
    creators_menu = page.locator(
        "div[role='menuitem'] div[data-id='menu-anchor']:has-text('Creators')"
    ).or_(page.locator("div[role='menuitem'] div[data-id='menu-anchor']:has-text('主播')"))
    # 关系管理：优先 data-id；兼容中英文文案（界面可能不暴露同一属性）
    relation_item = (
        page.locator("div[data-id='menu-anchor-relation']")
        .or_(page.locator("div[role='menuitem'] div[data-id='menu-anchor']:has-text('关系管理')"))
        .or_(page.locator("div[role='menuitem'] div[data-id='menu-anchor']:has-text('Relationship management')"))
    )

    def open_relationship_menu_once() -> None:
        """展开侧栏并点击「关系管理」，进入关系页（不强制此时已有邀请按钮）。"""
        last_err: Exception | None = None
        for attempt in range(2):
            _human_click_locator(page, creators_menu)
            _human_pause(page, 400, 800)
            try:
                relation_item.first.wait_for(state="visible", timeout=15000)
                break
            except Exception as e:
                last_err = e
                if attempt == 0:
                    log("[阶段2] 未出现「关系管理」入口，将再次点击主播/Creators 后检测。")
                    _human_pause(page, 300, 600)
                    continue
                raise RuntimeError(
                    "点击主播/Creators 两次后仍未出现关系管理入口，请检查侧栏是否加载完成或语言布局是否变更。"
                ) from last_err

        _human_click_locator(page, relation_item)
        _human_pause(page, 400, 800)

    # 1) 进入页面后立刻检测邀请按钮（无需先点侧栏；当前已在关系页时可直接进入查询）
    if _is_invite_host_button_visible(page, timeout_ms=invite_detect_ms):
        log("[阶段2] 已检测到邀请按钮，进入查询输入。")
        _open_invite_host_dialog(page)
        return

    log("[阶段2] 当前页 12 秒内未见邀请按钮，执行侧栏导航：主播/Creators → 关系管理。")
    creators_menu.first.wait_for(state="visible", timeout=60000)
    open_relationship_menu_once()

    if _is_invite_host_button_visible(page, timeout_ms=invite_detect_ms):
        log("[阶段2] 已检测到邀请按钮，进入查询输入。")
        _open_invite_host_dialog(page)
        return

    log("[阶段2] 导航后仍未检测到邀请按钮，启动兜底：重复点击主播/Creators 并每次检测「关系管理」入口（最多 3 次）。")

    for fb in range(3):
        _human_click_locator(page, creators_menu)
        _human_pause(page, 400, 800)
        try:
            relation_item.first.wait_for(state="visible", timeout=12000)
        except Exception:
            log(f"[阶段2] 兜底 {fb + 1}/3：未出现「关系管理」入口，将再次点击主播/Creators。")
            continue

        _human_click_locator(page, relation_item)
        _human_pause(page, 400, 800)

        if _is_invite_host_button_visible(page, timeout_ms=invite_detect_ms):
            log(f"[阶段2] 兜底 {fb + 1}/3：已检测到邀请按钮，进入查询输入。")
            _open_invite_host_dialog(page)
            return

        log(f"[阶段2] 兜底 {fb + 1}/3：已打开关系管理但仍无邀请按钮，若未满 3 次将继续重试。")

    raise RuntimeError(
        "阶段2 兜底 3 次后仍未出现「邀请主播/Invite creators」按钮，或无法稳定出现「关系管理」入口。"
    )


def _is_unqualified_status(status_text: str) -> bool:
    """中英文后台查询结果：红标/不可邀请等视为不合格。"""
    s = status_text.strip()
    if not s:
        return True
    low = s.lower()
    if low == "not found":
        return True
    if "未找到" in s or s == "找不到":
        return True
    if "用户不存在" in s:
        return True
    if "地区不匹配" in s:
        return True
    if "unsupported region" in low:
        return True
    if "user does not exist" in low:
        return True
    if "不符合条件" in s:
        return True
    if "已加入其它公会" in s:
        return True
    if "其它原因" in s:
        return True
    return False


def parse_result_rows(page: Page, expected_names: List[str]) -> list[dict]:
    page.locator("div[data-id='host-table']").wait_for(state="visible", timeout=60000)
    _human_pause(page, 200, 500)
    rows = page.locator("div[data-id='host-table'] tbody.semi-table-tbody tr[role='row']").or_(
        page.locator("div[data-id='host-table'] tbody tr[role='row']")
    )
    row_count = rows.count()
    results: list[dict] = []
    collected = time.strftime("%Y-%m-%d %H:%M:%S")
    for i in range(row_count):
        row = rows.nth(i)
        display_id = (row.get_attribute("data-row-key") or "").strip()
        for sel in (
            "[data-e2e-tag='common_anchorInfo_username'] .displayIDStyle-QPyodE span",
            "[data-e2e-tag='common_anchorInfo_username'] p.semi-typography span",
            "div[data-id='creator'] [data-e2e-tag='common_anchorInfo_username'] span span",
            "div[data-id='creator'] p.semi-typography span span",
        ):
            loc = row.locator(sel)
            if loc.count() == 0:
                continue
            display_id = (loc.first.text_content() or "").strip()
            if display_id:
                break
        status_main = (row.locator("div.liveplatform-status-tag div.semi-tag-content").first.text_content() or "").strip()
        status_extra = (row.locator("div.liveplatform-status-tag .liveplatform-status-tag_extra-bottom").first.text_content() or "").strip()
        query_status = status_main
        if status_extra:
            query_status = f"{status_main}|{status_extra}" if status_main else status_extra
        has_invite_btn = row.locator("button[data-id='invite-pillar-regular']").count() > 0
        qualified = has_invite_btn or ("可邀请" in status_main) or ("invitable" in status_main.lower())
        results.append(
            {
                "display_id": display_id,
                "nickname": display_id,
                "query_status": query_status,
                "status_text": query_status,
                "qualified": "合格" if qualified else "不合格",
                "collection_time": collected,
                "has_invite_button": "1" if has_invite_btn else "0",
            }
        )
    if not results:
        for name in expected_names:
            results.append(
                {
                    "display_id": name,
                    "nickname": name,
                    "query_status": "No result row",
                    "status_text": "No result row",
                    "qualified": "不合格",
                    "collection_time": collected,
                }
            )
    return results


QUERY_RESULT_CSV_FIELDS = [
    "display_id",
    "query_status",
    "follower_count",
    "user_count",
    "following_count",
    "anchor_id",
    "room_id",
    "avatar",
    "title",
    "collection_time",
    "qualified",
]

INVITABLE_RESULT_CSV_FIELDS = [
    "display_id",
    "query_status",
    "qualified",
    "collection_time",
    "follower_count",
    "user_count",
    "following_count",
    "anchor_id",
    "room_id",
    "avatar",
    "title",
]


def _enrich_query_rows_from_clean_csv(rows: list[dict]) -> list[dict]:
    """按 接口_clean.csv 的「用户名(uniqueId)」补全阶段2导出中缺失的列。"""
    zh_by_field = {
        "follower_count": "粉丝数(followerCount)",
        "following_count": "关注数(followingCount)",
        "anchor_id": "用户ID",
        "room_id": "当前直播间ID(roomId)",
        "avatar": "直播间-封面URL",
        "title": "直播间-标题",
    }
    uid_col = "用户名(uniqueId)"
    by_uid: dict[str, dict[str, str]] = {}
    if not CLEAN_CSV_PATH.exists():
        return rows
    try:
        with CLEAN_CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or uid_col not in reader.fieldnames:
                return rows
            for z in reader:
                uid = (z.get(uid_col) or "").strip()
                if not uid:
                    continue
                by_uid[uid] = {k: (z.get(zh) or "").strip() for k, zh in zh_by_field.items()}
    except Exception:
        return rows

    out: list[dict] = []
    for r in rows:
        uid = (r.get("display_id") or r.get("nickname") or "").strip()
        merged = dict(r)
        extra = by_uid.get(uid, {})
        for k, v in extra.items():
            if not str(merged.get(k, "")).strip():
                merged[k] = v
        for fn in QUERY_RESULT_CSV_FIELDS:
            merged.setdefault(fn, "")
        out.append(merged)
    return out


def run_batch_query(page: Page, names: List[str]) -> list[dict]:
    textarea = page.locator("textarea[data-testid='inviteHostTextArea']")
    _human_type_multiline(page, textarea, "\n".join(names))
    _human_pause(page, 250, 600)
    # data-id 中英文一致；备用文案「下一步」「Next」
    next_btn = page.locator("button[data-id='invite-host-next']").or_(
        page.locator("button:has-text('下一步')")
    ).or_(page.locator("button:has-text('Next')"))
    _human_click_locator(page, next_btn)
    page.locator("div[data-id='host-info']").wait_for(state="visible", timeout=60000)
    results = parse_result_rows(page, names)
    back_btn = page.locator("button[data-id='invite-host-back']").or_(
        page.locator("button:has-text('返回')")
    ).or_(page.locator("button:has-text('Back')"))
    back_btn.first.wait_for(state="visible", timeout=30000)
    _human_click_locator(page, back_btn)
    textarea.first.wait_for(state="visible", timeout=30000)
    return results


def save_query_results_append(rows: list[dict], output_path: Path, *, on_log: Callable[[str], None] | None = None) -> None:
    """阶段2：全量查询结果按用户名去重后追加写入 CSV（每批写一次）。"""
    log = on_log or (lambda s: print(s, flush=True))
    enriched = _enrich_query_rows_from_clean_csv(rows)
    if not enriched:
        return

    existing_uids: set[str] = set()
    if output_path.exists():
        try:
            with output_path.open("r", encoding="utf-8-sig", newline="") as rf:
                reader = csv.DictReader(rf)
                for z in reader:
                    uid = str((z.get("display_id") or "") or "").strip().lower()
                    if uid:
                        existing_uids.add(uid)
        except Exception:
            existing_uids = set()

    to_append: list[dict] = []
    for r in enriched:
        uid = str((r.get("display_id") or r.get("nickname") or "") or "").strip()
        if not uid:
            continue
        key = uid.lower()
        if key in existing_uids:
            continue
        existing_uids.add(key)
        to_append.append(r)

    if not to_append:
        log("[阶段2] 全量结果本批无新增，跳过写入。")
        return

    write_header = not output_path.exists()
    mode = "w" if write_header else "a"
    with output_path.open(mode, encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=QUERY_RESULT_CSV_FIELDS, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        for r in to_append:
            writer.writerow({k: (r.get(k) or "") for k in QUERY_RESULT_CSV_FIELDS})
    log(f"[阶段2] 已追加全量结果: {output_path.name} (新增 {len(to_append)} 条)")


def save_invitable_results_append(rows: list[dict], output_path: Path, *, on_log: Callable[[str], None] | None = None) -> None:
    """阶段2：仅把“可邀请(合格)”记录写入独立 CSV，并采用追加新增模式。"""
    log = on_log or (lambda s: print(s, flush=True))
    enriched = _enrich_query_rows_from_clean_csv(rows)
    invitable_rows: list[dict] = []
    for r in enriched:
        status = str((r.get("query_status") or r.get("status_text") or "") or "").strip()
        qualified = str((r.get("qualified") or "") or "").strip()
        has_invite_btn = str((r.get("has_invite_button") or "") or "").strip() == "1"
        is_status_invitable = ("可邀请" in status) or ("invitable" in status.lower())
        if has_invite_btn or qualified == "合格" or is_status_invitable:
            invitable_rows.append(r)
    if not invitable_rows:
        log("[阶段2] 可邀请结果无新增候选，跳过写入独立文件。")
        return

    existing_uids: set[str] = set()
    if output_path.exists():
        try:
            with output_path.open("r", encoding="utf-8-sig", newline="") as rf:
                reader = csv.DictReader(rf)
                for z in reader:
                    uid = str((z.get("display_id") or "") or "").strip().lower()
                    if uid:
                        existing_uids.add(uid)
        except Exception:
            existing_uids = set()

    to_append: list[dict] = []
    for r in invitable_rows:
        uid = str((r.get("display_id") or r.get("nickname") or "") or "").strip()
        if not uid:
            continue
        key = uid.lower()
        if key in existing_uids:
            continue
        existing_uids.add(key)
        to_append.append(r)

    if not to_append:
        log("[阶段2] 可邀请结果均已存在，未追加新行。")
        return

    write_header = not output_path.exists()
    mode = "w" if write_header else "a"
    with output_path.open(mode, encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=INVITABLE_RESULT_CSV_FIELDS, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        for r in to_append:
            writer.writerow({k: (r.get(k) or "") for k in INVITABLE_RESULT_CSV_FIELDS})
    log(f"[阶段2] 已追加可邀请结果: {output_path.name} (新增 {len(to_append)} 条)")


def backfill_query_results_to_clean_csv(rows: list[dict], *, on_log: Callable[[str], None] | None = None) -> None:
    """阶段2：按「用户名(uniqueId)」把查询状态回填到 接口_clean.csv，并把列顺序调整为：用户名第1列，检查状态第2列。"""
    log = on_log or (lambda s: print(s, flush=True))
    if not CLEAN_CSV_PATH.exists():
        return

    by_uid: dict[str, str] = {}
    for r in rows:
        uid = str((r.get("display_id") or r.get("nickname") or "") or "").strip()
        if not uid:
            continue
        st = str((r.get("query_status") or r.get("status_text") or "") or "").strip()
        by_uid[uid] = st
    if not by_uid:
        return

    try:
        with CLEAN_CSV_PATH.open("r", encoding="utf-8-sig", newline="") as rf:
            reader = csv.reader(rf)
            header = next(reader, None)
            if not header:
                return
            header = list(header)
            if "用户名(uniqueId)" not in header:
                return
            rows_in = [r for r in reader]
    except Exception:
        return

    uid_old_idx = header.index("用户名(uniqueId)")

    # 先保证存在检查状态列
    if CHECK_STATUS_COL not in header:
        header.insert(uid_old_idx + 1, CHECK_STATUS_COL)
        # 插入后需要把现有行同步补空列
        for r in rows_in:
            r.insert(uid_old_idx + 1, "")

    # 重新计算索引（可能已插入）
    uid_old_idx = header.index("用户名(uniqueId)")
    st_old_idx = header.index(CHECK_STATUS_COL)

    # 调整列顺序：用户名第1列，检查状态第2列且相邻
    new_header = [c for c in header if c not in ("用户名(uniqueId)", CHECK_STATUS_COL)]
    new_header = ["用户名(uniqueId)", CHECK_STATUS_COL] + new_header

    # 写新文件并替换
    tmp_path = CLEAN_CSV_PATH.with_suffix(".tmp.csv")
    updated = 0
    try:
        with tmp_path.open("w", encoding="utf-8-sig", newline="") as wf:
            writer = csv.writer(wf)
            writer.writerow(new_header)
            for r in rows_in:
                if not r:
                    continue
                # 保证行长度足够
                if len(r) < len(header):
                    r = r + [""] * (len(header) - len(r))
                uid = (r[uid_old_idx] or "").strip()
                status = by_uid.get(uid, "")
                r[st_old_idx] = status
                if status:
                    updated += 1
                row_map = {header[i]: r[i] for i in range(len(header))}
                writer.writerow([row_map.get(col, "") for col in new_header])
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        return

    try:
        tmp_path.replace(CLEAN_CSV_PATH)
    except Exception:
        return
    log(f"[阶段2] 已回填检查状态到 {CLEAN_CSV_PATH.name}，匹配更新 {updated} 条（按用户名一一回填）。")


def run_backstage_query(
    ws_endpoint: str,
    *,
    on_log: Callable[[str], None] | None = None,
    skip_final_input: bool = False,
    on_query_row: Callable[[str, str], None] | None = None,
) -> None:
    log = on_log or (lambda s: print(s, flush=True))
    usernames = load_usernames(CLEAN_CSV_PATH)
    if not usernames:
        log(f"[阶段2] {CLEAN_CSV_PATH.name} 的 '用户名(uniqueId)' 列没有可用数据。")
        return

    # 第二阶段去重机制：
    # 1) 对将要处理的用户名输入自身去重（忽略大小写，保留第一次出现的顺序）
    # 2) 读取 invite_check_result.csv 的 display_id 列，跳过历史已查询过的账号
    seen_in_input: set[str] = set()
    deduped_usernames: list[str] = []
    for u in usernames:
        key = (u or "").strip().lower()
        if not key or key in seen_in_input:
            continue
        seen_in_input.add(key)
        deduped_usernames.append((u or "").strip())
    usernames = deduped_usernames

    existing = _load_existing_display_ids(QUERY_RESULT_CSV_PATH)
    if existing:
        before = len(usernames)
        usernames = [u for u in usernames if (u or "").strip().lower() not in existing]
        skipped = before - len(usernames)
        log(f"[阶段2] 去重完成：输入去重后 {before} 个；历史结果 {len(existing)} 个；本次跳过 {skipped} 个。")
    else:
        log(f"[阶段2] 去重完成：输入去重后 {len(usernames)} 个；未检测到历史结果文件或 display_id 列为空。")

    if not usernames:
        log("[阶段2] 所有用户名都已存在于 invite_check_result.csv，本次无需再查询。")
        return

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(ws_endpoint)
        contexts = browser.contexts
        context = contexts[0] if contexts else browser.new_context()
        page = context.new_page()
        setup_request_filters(page)
        page.goto(BACKSTAGE_URL, wait_until="domcontentloaded", timeout=120000)
        wait_until_page_ready(page)

        if is_logged_in(page):
            log("[阶段2] 检测到已登录，跳过登录。")
        else:
            log("[阶段2] 未登录，执行登录流程。")
            click_login_and_signin(page)
            page.wait_for_timeout(2000)

        goto_manage_relationship(page, on_log=log)

        batches = chunk_items(usernames, BATCH_SIZE)
        log(f"[阶段2] 共 {len(usernames)} 个用户名，分 {len(batches)} 批查询。")
        for idx, batch in enumerate(batches, start=1):
            log(f"[阶段2] 开始第 {idx}/{len(batches)} 批，数量: {len(batch)}")
            batch_results = run_batch_query(page, batch)
            # 每批完成立即写入，避免仅在全部批次结束后才落盘
            save_query_results_append(batch_results, QUERY_RESULT_CSV_PATH, on_log=log)
            save_invitable_results_append(batch_results, INVITABLE_RESULT_CSV_PATH, on_log=log)
            backfill_query_results_to_clean_csv(batch_results, on_log=log)
            if on_query_row:
                for r in batch_results:
                    did = (r.get("display_id") or r.get("nickname") or "").strip()
                    st = (r.get("query_status") or r.get("status_text") or "").strip()
                    if did:
                        on_query_row(did, st)

        log(
            f"[阶段2] 查询完成，输出: {QUERY_RESULT_CSV_PATH.name}；"
            f"可邀请输出: {INVITABLE_RESULT_CSV_PATH.name}"
        )
        if not skip_final_input:
            input("流程完成，按回车关闭浏览器...")
        browser.close()


def main() -> None:
    raw = input("请输入阶段1抓取条数(默认10): ").strip()
    capture_count = int(raw) if raw.isdigit() and int(raw) > 0 else 10
    print("正在获取指纹浏览器环境列表...")
    env_list = _fetch_env_list()
    selected = _choose_env(env_list)
    account_id = str(selected.get("shopId") or "").strip()
    if not account_id:
        raise RuntimeError("所选环境缺少 shopId，无法启动。")

    print(f"正在启动指纹浏览器环境: {selected.get('accountName', '')} ({account_id})")
    ws_endpoint = _start_fingerprint_browser(account_id)
    print(f"将先抓取 {capture_count} 条，再执行后台查询。")
    asyncio.run(run_capture_and_clean(capture_count, ws_endpoint))
    run_backstage_query(ws_endpoint)


class _IntegratedWorkerThread(threading.Thread):
    """指纹浏览器 WS → 阶段1(async CDP) → 可选阶段2(sync CDP)。"""

    def __init__(
        self,
        *,
        shop_id: str,
        capture_count: int,
        run_phase2: bool,
        on_log: Callable[[str], None],
        on_room: Callable[[dict[str, Any], int], None],
        on_query_row: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self._shop_id = shop_id
        self._capture_count = capture_count
        self._run_phase2 = run_phase2
        self._on_log = on_log
        self._on_room = on_room
        self._on_query_row = on_query_row
        self._stop_flag = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_async: asyncio.Event | None = None
        self._start_p1: asyncio.Event | None = None
        self._done = threading.Event()
        self._exc: BaseException | None = None
        self._ws_endpoint = ""
        self._force_phase2 = threading.Event()

    def request_stop(self) -> None:
        self._stop_flag.set()
        loop = self._loop
        ev = self._stop_async
        if loop and ev:
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass

    def request_force_phase2(self) -> None:
        """
        强制执行阶段2：
        - 立即停止阶段1（若尚未开始/正在等待开始，也会因 stop_event 而退出）
        - 并确保阶段2在阶段1退出后执行
        """
        self._force_phase2.set()
        self._run_phase2 = True
        self.request_stop()

    def request_start_phase1(self) -> None:
        loop = self._loop
        ev = self._start_p1
        if loop and ev:
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass

    def run(self) -> None:
        phase1_exc: BaseException | None = None
        try:
            self._on_log("正在通过本地 API 启动指纹浏览器环境...")
            self._ws_endpoint = _start_fingerprint_browser(self._shop_id)
            self._on_log("指纹浏览器已启动，正在连接 CDP 并打开 TikTok LIVE...")
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._stop_async = asyncio.Event()
            self._start_p1 = asyncio.Event()
            self._loop.run_until_complete(
                run_capture_and_clean(
                    self._capture_count,
                    self._ws_endpoint,
                    start_event=self._start_p1,
                    stop_event=self._stop_async,
                    on_log=self._on_log,
                    on_room=self._on_room,
                )
            )
        except BaseException as exc:
            phase1_exc = exc
        finally:
            try:
                if self._loop and not self._loop.is_closed():
                    self._loop.close()
            except Exception:
                pass
            self._loop = None

        if phase1_exc is not None:
            self._exc = phase1_exc
            self._on_log(f"[阶段1] 异常: {phase1_exc}")
        elif self._stop_flag.is_set():
            if not self._force_phase2.is_set():
                self._on_log("[流程] 已停止。")

        if self._force_phase2.is_set():
            self._on_log("[流程] 已触发强制执行阶段2，将跳过/中止阶段1并执行后台查询。")

        if self._run_phase2 or self._force_phase2.is_set():
            try:
                run_backstage_query(
                    self._ws_endpoint,
                    on_log=self._on_log,
                    skip_final_input=True,
                    on_query_row=self._on_query_row,
                )
            except BaseException as exc:
                self._exc = exc
                self._on_log(f"[阶段2] 异常: {exc}")
        else:
            self._on_log("[流程] 未勾选「阶段1完成后执行阶段2」，已结束。")

        self._done.set()

    def join_and_raise(self, timeout: float | None = None) -> None:
        self.join(timeout=timeout)
        if self._exc:
            raise self._exc


def run_qt_ui() -> None:
    try:
        from PyQt5 import QtCore, QtGui, QtWidgets
    except Exception as exc:
        raise RuntimeError("未安装 PyQt5，请先执行: pip install PyQt5") from exc

    class MainWindow(QtWidgets.QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("一体化：TikTok 抓取 + 后台查询（指纹浏览器）")
            self.setMinimumSize(1280, 720)

            self._thread: _IntegratedWorkerThread | None = None
            self._rows_limit = 2000
            self._auto_scroll_log = True
            self._phase1_started = False

            central = QtWidgets.QWidget()
            self.setCentralWidget(central)
            root = QtWidgets.QVBoxLayout(central)

            row1 = QtWidgets.QHBoxLayout()
            row1.addWidget(QtWidgets.QLabel("指纹环境:"))
            self.combo_env = QtWidgets.QComboBox()
            self.combo_env.setMinimumWidth(320)
            row1.addWidget(self.combo_env, 1)
            self.btn_refresh_env = QtWidgets.QPushButton("刷新环境列表")
            row1.addWidget(self.btn_refresh_env)
            row1.addWidget(QtWidgets.QLabel("阶段1条数:"))
            self.spin_count = QtWidgets.QSpinBox()
            self.spin_count.setRange(1, 9999)
            self.spin_count.setValue(10)
            row1.addWidget(self.spin_count)
            self.chk_phase2 = QtWidgets.QCheckBox("阶段1完成后执行阶段2（后台查询）")
            self.chk_phase2.setChecked(True)
            row1.addWidget(self.chk_phase2)
            root.addLayout(row1)

            top_bar = QtWidgets.QHBoxLayout()
            top_bar.setContentsMargins(0, 0, 0, 0)
            root.addLayout(top_bar)

            self.status_label = QtWidgets.QLabel("请选择环境后点击「启动指纹浏览器」")
            sf = self.status_label.font()
            sf.setPointSize(11)
            sf.setBold(True)
            self.status_label.setFont(sf)

            self.btn_launch = QtWidgets.QPushButton("启动指纹浏览器并打开 TikTok")
            self.btn_phase1 = QtWidgets.QPushButton("开始阶段1（进直播间并抓取）")
            self.btn_force_phase2 = QtWidgets.QPushButton("强制执行阶段2（停止阶段1）")
            self.btn_stop = QtWidgets.QPushButton("停止")
            self.btn_phase1.setEnabled(False)
            self.btn_force_phase2.setEnabled(False)
            self.btn_stop.setEnabled(False)

            self.chk_autoscroll = QtWidgets.QCheckBox("日志自动滚动")
            self.chk_autoscroll.setChecked(True)
            self.spin_rows = QtWidgets.QSpinBox()
            self.spin_rows.setRange(200, 50000)
            self.spin_rows.setSingleStep(200)
            self.spin_rows.setValue(self._rows_limit)
            self.btn_clear_log = QtWidgets.QPushButton("清空日志")

            top_bar.addWidget(self.status_label, 1)
            top_bar.addWidget(self.btn_launch)
            top_bar.addWidget(self.btn_phase1)
            top_bar.addWidget(self.btn_force_phase2)
            top_bar.addWidget(self.btn_stop)
            top_bar.addSpacing(10)
            top_bar.addWidget(self.chk_autoscroll)
            top_bar.addWidget(QtWidgets.QLabel("表格保留行数"))
            top_bar.addWidget(self.spin_rows)
            top_bar.addWidget(self.btn_clear_log)

            splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
            root.addWidget(splitter, 1)

            self.table = QtWidgets.QTableWidget()
            self.table.setColumnCount(10)
            self.table.setHorizontalHeaderLabels(
                [
                    "账号ID(display_id)",
                    "粉丝数(follower_count)",
                    "用户数(user_count)",
                    "关注数(following_count)",
                    "直播主ID(anchor_id)",
                    "房间ID(room_id)",
                    "头像URL(avatar)",
                    "直播标题(title)",
                    "采集时间(collection_time)",
                    "查询状态",
                ]
            )
            self.table.horizontalHeader().setStretchLastSection(True)
            for col, mode in [
                (0, QtWidgets.QHeaderView.Interactive),
                (1, QtWidgets.QHeaderView.ResizeToContents),
                (2, QtWidgets.QHeaderView.ResizeToContents),
                (3, QtWidgets.QHeaderView.ResizeToContents),
                (4, QtWidgets.QHeaderView.Interactive),
                (5, QtWidgets.QHeaderView.Interactive),
                (6, QtWidgets.QHeaderView.Interactive),
                (7, QtWidgets.QHeaderView.Interactive),
                (8, QtWidgets.QHeaderView.ResizeToContents),
                (9, QtWidgets.QHeaderView.Interactive),
            ]:
                self.table.horizontalHeader().setSectionResizeMode(col, mode)
            self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
            self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
            self.table.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
            self.table.setAlternatingRowColors(True)
            self.table.setWordWrap(False)
            self.table.verticalHeader().setVisible(False)
            splitter.addWidget(self.table)

            log_panel = QtWidgets.QWidget()
            log_layout = QtWidgets.QVBoxLayout(log_panel)
            log_layout.setContentsMargins(0, 0, 0, 0)
            lt = QtWidgets.QLabel("日志")
            ltf = lt.font()
            ltf.setBold(True)
            lt.setFont(ltf)
            self.log_text = QtWidgets.QPlainTextEdit()
            self.log_text.setReadOnly(True)
            self.log_text.setMaximumBlockCount(5000)
            self.log_text.setWordWrapMode(QtGui.QTextOption.NoWrap)
            self.log_text.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
            log_layout.addWidget(lt)
            log_layout.addWidget(self.log_text, 1)
            splitter.addWidget(log_panel)
            splitter.setStretchFactor(0, 3)
            splitter.setStretchFactor(1, 2)

            self._signal_log.connect(self._append_log)
            self._signal_room.connect(self._append_room)
            self._signal_query_status.connect(self._apply_query_status)
            self._signal_done.connect(self._on_done)

            self.btn_refresh_env.clicked.connect(self._refresh_envs)
            self.btn_launch.clicked.connect(self._launch)
            self.btn_phase1.clicked.connect(self._start_phase1)
            self.btn_force_phase2.clicked.connect(self._force_phase2)
            self.btn_stop.clicked.connect(self._stop)
            self.btn_clear_log.clicked.connect(self.log_text.clear)
            self.chk_autoscroll.toggled.connect(lambda c: setattr(self, "_auto_scroll_log", bool(c)))
            self.spin_rows.valueChanged.connect(self._on_rows_limit_changed)

            self._refresh_envs()

        _signal_log = QtCore.pyqtSignal(str)
        _signal_room = QtCore.pyqtSignal(dict, int)
        _signal_query_status = QtCore.pyqtSignal(str, str)
        _signal_done = QtCore.pyqtSignal()

        def closeEvent(self, event) -> None:
            self._stop()
            super().closeEvent(event)

        def _on_rows_limit_changed(self, v: int) -> None:
            self._rows_limit = int(v)
            while self.table.rowCount() > self._rows_limit:
                self.table.removeRow(0)

        def _append_log(self, msg: str) -> None:
            ts = time.strftime("%H:%M:%S")
            self.log_text.appendPlainText(f"[{ts}] {msg}")
            self.status_label.setText(msg)
            if self._auto_scroll_log:
                sb = self.log_text.verticalScrollBar()
                sb.setValue(sb.maximum())

        def _append_room(self, room_json: dict, idx: int) -> None:
            _ = idx
            f = _capture_table_fields_from_room(room_json)
            vals = [
                f["display_id"],
                f["follower_count"],
                f["user_count"],
                f["following_count"],
                f["anchor_id"],
                f["room_id"],
                f["avatar"],
                f["title"],
                f["collection_time"],
                f["query_status"],
            ]
            r = self.table.rowCount()
            self.table.insertRow(r)
            for c, v in enumerate(vals):
                item = QtWidgets.QTableWidgetItem(str(v))
                self.table.setItem(r, c, item)
            if self.table.rowCount() > self._rows_limit:
                self.table.removeRow(0)
            self.table.scrollToBottom()

        def _apply_query_status(self, display_id: str, status: str) -> None:
            key = (display_id or "").strip()
            if not key:
                return
            for r in range(self.table.rowCount()):
                it0 = self.table.item(r, 0)
                if it0 and it0.text().strip() == key:
                    cur = self.table.item(r, 9)
                    if cur:
                        cur.setText(status)
                    else:
                        self.table.setItem(r, 9, QtWidgets.QTableWidgetItem(status))
                    return

        def _refresh_envs(self) -> None:
            self.combo_env.clear()
            try:
                envs = _fetch_env_list()
                for item in envs:
                    sid = str(item.get("shopId") or "").strip()
                    name = str(item.get("accountName") or "").strip() or "(未命名)"
                    self.combo_env.addItem(f"{name}  |  shopId={sid}", sid)
                self._append_log(f"已加载 {len(envs)} 个指纹环境。")
            except Exception as exc:
                self._append_log(f"刷新环境失败（请确认本地指纹服务 {LOCAL_API_BASE} 已启动）: {exc}")

        def _launch(self) -> None:
            if self._thread and self._thread.is_alive():
                return
            shop_id = self.combo_env.currentData()
            if not shop_id or not str(shop_id).strip():
                self._append_log("请先选择有效的指纹环境（需含 shopId）。")
                return
            self.table.setRowCount(0)
            self.log_text.clear()
            self._phase1_started = False
            self.btn_launch.setEnabled(False)
            self.btn_refresh_env.setEnabled(False)
            self.combo_env.setEnabled(False)
            self.spin_count.setEnabled(False)
            self.chk_phase2.setEnabled(False)
            self.btn_phase1.setEnabled(True)
            self.btn_force_phase2.setEnabled(True)
            self.btn_stop.setEnabled(True)

            def on_log(s: str) -> None:
                self._signal_log.emit(s)

            def on_room(room_json: dict, idx: int) -> None:
                self._signal_room.emit(room_json, idx)

            def on_query_row(did: str, st: str) -> None:
                self._signal_query_status.emit(did, st)

            self._thread = _IntegratedWorkerThread(
                shop_id=str(shop_id).strip(),
                capture_count=int(self.spin_count.value()),
                run_phase2=self.chk_phase2.isChecked(),
                on_log=on_log,
                on_room=on_room,
                on_query_row=on_query_row if self.chk_phase2.isChecked() else None,
            )
            self._thread.start()

            checker = QtCore.QTimer(self)
            checker.setInterval(500)

            def poll_done():
                if not self._thread or self._thread.is_alive():
                    return
                checker.stop()
                self._signal_done.emit()

            checker.timeout.connect(poll_done)
            checker.start()

        def _start_phase1(self) -> None:
            if not self._thread or not self._thread.is_alive():
                return
            if self._phase1_started:
                return
            self._phase1_started = True
            self.btn_phase1.setEnabled(False)
            self._append_log("已触发开始阶段1。")
            self._thread.request_start_phase1()

        def _force_phase2(self) -> None:
            if not self._thread or not self._thread.is_alive():
                return
            self.btn_phase1.setEnabled(False)
            self.btn_force_phase2.setEnabled(False)
            self._append_log("已触发强制执行阶段2：将停止阶段1并开始后台查询。")
            self._thread.request_force_phase2()

        def _stop(self) -> None:
            if self._thread and self._thread.is_alive():
                self._append_log("正在停止…")
                self._thread.request_stop()

        def _on_done(self) -> None:
            self.btn_launch.setEnabled(True)
            self.btn_refresh_env.setEnabled(True)
            self.combo_env.setEnabled(True)
            self.spin_count.setEnabled(True)
            self.chk_phase2.setEnabled(True)
            self.btn_phase1.setEnabled(False)
            self.btn_force_phase2.setEnabled(False)
            self.btn_stop.setEnabled(False)
            self._phase1_started = False
            self._append_log("任务线程已结束。")
            if self._thread:
                try:
                    self._thread.join_and_raise(timeout=0)
                except Exception as exc:
                    self._append_log(f"任务异常: {exc}")

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("TikTok Integrated")
    win = MainWindow()
    win.showMaximized()
    sys.exit(app.exec_())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cli", action="store_true", help="命令行交互模式（原 main 流程）")
    args = parser.parse_args()
    if args.cli:
        main()
    else:
        run_qt_ui()
