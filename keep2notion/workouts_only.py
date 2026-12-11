"""Manual recovery: read Keep workouts; optionally create missing workout rows only."""

import os
import re
from collections import Counter
from datetime import date

import pendulum
import requests
from dotenv import load_dotenv

from keep2notion.config import workout_properties_type_dict
from keep2notion.notion_helper import NotionHelper
from keep2notion.utils import get_properties

ORIGIN = "https://api.gotokeep.com"
TIMEOUT = (10, 30)
MAX_PAGES = 5000
KINDS = {"running": "跑步", "hiking": "步行", "cycling": "骑行"}
UA = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:78.0) Gecko/20100101 Firefox/78.0"


class RecoveryError(Exception):
    """Message contains no data from accounts or API responses."""


class WorkoutNotion(NotionHelper):
    def __init__(self):
        self.database_id_dict = {}
        self.database_name_dict = self.database_name_dict.copy()
        self.relation_cache = {}
        super().__init__()

    def write_database_id(self, database_id):
        # Recovery never feeds the heatmap job.
        pass

    def find_relation(self, database, title):
        if not database or not title:
            return None
        key = (database, title)
        if key not in self.relation_cache:
            result = self.client.databases.query(
                database_id=database, filter={"property": "标题", "title": {"equals": title}},
                page_size=2,
            )
            rows = result["results"]
            self.relation_cache[key] = rows[0]["id"] if len(rows) == 1 and not result.get("has_more") else None
        return self.relation_cache[key]


def keep_data(session, method, path, **kwargs):
    result = session.request(method, ORIGIN + path, timeout=TIMEOUT,
                             allow_redirects=False, **kwargs)
    if not result.ok or not 200 <= result.status_code < 300:
        raise RecoveryError(f"Keep returned HTTP {result.status_code}; stopped.")
    obj = result.json()
    if not isinstance(obj, dict) or obj.get("ok") is False or not isinstance(obj.get("data"), dict):
        raise RecoveryError("Unexpected Keep response; stopped.")
    return obj["data"]


def login(session):
    data = keep_data(session, "POST", "/v1.1/users/login", data={
        "countryCode": os.getenv("COUNTRY_CODE") or "86",
        "mobile": os.environ["KEEP_MOBILE"],
        "password": os.environ["KEEP_PASSWORD"],
    })
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise RecoveryError("Keep login did not return a token.")
    session.headers["Authorization"] = f"Bearer {token}"


def workouts_from_keep(session, since_ms):
    cursor = "0"
    seen = {cursor}
    found = {}
    for _ in range(MAX_PAGES):
        data = keep_data(session, "GET", "/pd/v3/stats/detail",
                         params={"dateUnit": "all", "type": "all", "lastDate": cursor})
        for record in data["records"]:
            for wrapped in record["logs"]:
                if wrapped.get("type") != "stats":
                    continue
                log = wrapped["stats"]
                if log.get("isDoubtful"):
                    continue
                ts = int(log["endTime"])
                if ts >= since_ms:
                    workout_id = log["id"]
                    if not isinstance(workout_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", workout_id):
                        raise RecoveryError("Unexpected Keep workout identifier; stopped.")
                    found.setdefault(workout_id, log)
        next_cursor = data["lastTimestamp"]
        if next_cursor is None or str(next_cursor) == "0" or next_cursor == "":
            return sorted(found.values(), key=lambda log: (int(log["endTime"]), log["id"]))
        cursor = str(next_cursor)
        if not cursor.isdecimal() or cursor in seen:
            raise RecoveryError("Keep pagination did not advance; stopped.")
        seen.add(cursor)
    raise RecoveryError("Keep pagination exceeded the safety limit.")


def notion_id_counts(notion):
    rows = notion.query_all(notion.workout_database_id)
    ids = Counter()
    for row in rows:
        key = "".join(item.get("plain_text", "") for item in
                      row.get("properties", {}).get("Id", {}).get("rich_text", []))
        if key:
            ids[key] += 1
    return ids


def workout_properties(notion, session, schema, log, since_ms):
    kind = log["type"]
    if not isinstance(kind, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", kind):
        raise RecoveryError("Unexpected Keep workout type; stopped.")
    detail = keep_data(session, "GET", f"/pd/v3/{kind}log/{log['id']}")
    if detail.get("id") != log["id"] or int(detail["endTime"]) < since_ms:
        raise RecoveryError("Workout details did not match the expected record; stopped.")
    end = pendulum.from_timestamp(int(detail["endTime"]) / 1000, tz="Asia/Shanghai")
    heart = detail.get("heartRate") or {}
    fields = {
        "标题": log.get("name") or "运动", "Id": log["id"],
        "开始时间": int(detail["startTime"]) / 1000,
        "结束时间": int(detail["endTime"]) / 1000,
        "距离": round(detail.get("distance") or 0),
        "运动时长": detail.get("duration"), "平均配速": detail.get("averagePace"),
        "消耗热量": detail.get("calorie"), "平均心率": heart.get("averageHeartRate"),
        "最大心率": heart.get("maxHeartRate"),
    }
    props = get_properties({k: v for k, v in fields.items() if k in schema},
                           workout_properties_type_dict)
    iso = end.isocalendar()
    refs = {
        "年": (notion.year_database_id, [end.strftime("%Y")]),
        "月": (notion.month_database_id, [end.strftime("%Y年%m月")]),
        "周": (notion.week_database_id, [f"{iso.year}年第{iso.week}周"]),
        "日": (notion.day_database_id, [end.strftime("%Y年%m月%d日")]),
        "全部": (notion.all_database_id, ["全部"]),
        "运动类型": (notion.type_database_id, [log.get("name"), KINDS.get(kind)]),
    }
    for field, (database, titles) in refs.items():
        if schema.get(field, {}).get("type") != "relation":
            continue
        ids = list(dict.fromkeys(notion.find_relation(database, title) for title in titles))
        links = [{"id": value} for value in ids if value]
        if links:
            props[field] = {"relation": links}
    return props


def recover(notion, session, since, apply=False, limit=100):
    if not notion.workout_database_id:
        raise RecoveryError("The configured Notion page has no workout database.")
    meta = notion.client.databases.retrieve(database_id=notion.workout_database_id)
    schema = meta["properties"]
    required = {"标题": "title", "Id": "rich_text", "结束时间": "date"}
    if meta.get("id") != notion.workout_database_id or any(
        schema.get(name, {}).get("type") != kind for name, kind in required.items()
    ):
        raise RecoveryError("Unexpected Notion workout database schema; stopped.")
    since_ms = pendulum.datetime(since.year, since.month, since.day, tz="Asia/Shanghai").int_timestamp * 1000
    existing = notion_id_counts(notion)
    login(session)
    logs = [log for log in workouts_from_keep(session, since_ms) if log["id"] not in existing]
    if len(logs) > limit:
        raise RecoveryError("The manual run reached its record limit before writing.")
    prepared = [(log["id"], workout_properties(notion, session, schema, log, since_ms))
                for log in logs]
    if not apply or not prepared:
        return len(prepared)
    for _, properties in prepared:
        # No retry here: an uncertain create must not create duplicates.
        notion.client.pages.create(parent={"database_id": notion.workout_database_id},
                                   properties=properties, icon={"type": "emoji", "emoji": "🏃"})
    after = notion_id_counts(notion)
    if any(after[key] != 1 for key, _ in prepared):
        raise RecoveryError("Workout readback did not confirm exactly one page per new ID.")
    return len(prepared)


def main():
    load_dotenv()
    try:
        if not all(os.getenv(k) for k in ("KEEP_MOBILE", "KEEP_PASSWORD", "NOTION_TOKEN", "NOTION_PAGE")):
            raise RecoveryError("Missing Keep or Notion workflow secrets.")
        since = date.fromisoformat(os.environ["WORKOUTS_SINCE"])
        mode = os.environ.get("WORKOUTS_MODE", "preview")
        if mode not in ("preview", "apply"):
            raise RecoveryError("Invalid manual run mode.")
        with requests.Session() as session:
            session.headers.update({"User-Agent": UA})
            recover(WorkoutNotion(), session, since, apply=mode == "apply")
    except RecoveryError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # Avoid exposing credentials, workout data or database IDs in public Actions logs.
        raise SystemExit(f"Workout-only run failed ({type(exc).__name__}); inspect privately before retrying.") from None
    if mode == "preview":
        print("Workout-only preview passed. No Notion pages were written.")
    else:
        print("Workout-only apply passed, including ID readback. No chart was published.")


if __name__ == "__main__":
    main()
