from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from keep2notion import workouts_only as recovery

OLD = 1793980799000              # 2026-11-06 23:59:59 UTC+08
NOW = 1794000000000
SCHEMA = {key: {"type": val} for key, val in {
    "标题":"title","Id":"rich_text","开始时间":"date","结束时间":"date","运动时长":"number",
    "日":"relation","我的装备":"relation",
}.items()}

def entry(workout_id, end=NOW, **kwargs):
    return {"type":"stats","stats":{"id":workout_id,"endTime":end,"type":"running","name":"测试",**kwargs}}

class Keep:
    def __init__(self):
        self.headers = {}
        self.routes = []
        self.repeat_cursor = False
        self.bad_detail = False

    def request(self, method, url, **kwargs):
        route = url.removeprefix(recovery.ORIGIN)
        self.routes.append((method, route))
        assert kwargs["allow_redirects"] is False and kwargs["timeout"] == recovery.TIMEOUT
        if (method,route) == ("POST","/v1.1/users/login"):
            data = {"token":"fake"}
        elif (method,route) == ("GET","/pd/v3/stats/detail"):
            cur = kwargs["params"]["lastDate"]
            if cur == "0":
                items = [entry("existing"), entry("new"), entry("before", OLD), entry("doubtful", isDoubtful=True)]
                data = {"lastTimestamp":1,"records":[{"logs":items}]}
            else:
                assert cur == "1"
                data = {"lastTimestamp":1 if self.repeat_cursor else 0,"records":[{"logs":[entry("new")]}]}
        elif (method,route) == ("GET","/pd/v3/runninglog/new"):
            data = {"id":"unexpected" if self.bad_detail else "new","endTime":NOW,"startTime":NOW-60000,"duration":60}
        else:
            raise AssertionError("Unapproved Keep endpoint")
        return SimpleNamespace(ok=True,status_code=200,json=lambda:{"data": data})

class Notion:
    workout_database_id="workout"
    day_database_id="day"
    month_database_id=week_database_id=year_database_id=all_database_id=type_database_id=None

    def __init__(self):
        self.rows = ["existing"]
        self.writes = []
        self.lookups = []
        self.client = SimpleNamespace(databases=SimpleNamespace(retrieve=self.retrieve),
                                      pages=SimpleNamespace(create=self.create))

    def retrieve(self, database_id):
        assert database_id == self.workout_database_id
        return {"id":database_id,"properties":SCHEMA}

    def query_all(self, database_id):
        assert database_id == self.workout_database_id
        return [{"properties":{"Id":{"rich_text":[{"plain_text":i}]}}} for i in self.rows]

    def find_relation(self, database, title):
        self.lookups.append((database,title))
        return None

    def create(self, **request):
        assert request["parent"] == {"database_id":self.workout_database_id}
        assert "我的装备" not in request["properties"]
        self.writes.append(request)
        self.rows.append(request["properties"]["Id"]["rich_text"][0]["text"]["content"])

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.keep, self.notion = Keep(), Notion()
        self.since = date(2026,11,7)
        env = patch.dict("os.environ", {"KEEP_MOBILE":"fake","KEEP_PASSWORD":"fake"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_preview_no_writes_and_apply_idempotent(self):
        for mode, expected in ((False,1),(True,1),(True,0)):
            with self.subTest(mode=mode, expected=expected):
                self.assertEqual(recovery.recover(self.notion,self.keep,self.since,apply=mode),expected)
                if not mode:
                    self.assertEqual(self.notion.writes,[])
        self.assertEqual(self.notion.rows,["existing","new"])
        self.assertEqual(len(self.notion.writes),1)
        self.assertNotIn("日",self.notion.writes[0]["properties"])
        self.assertEqual(self.notion.writes[0]["properties"]["运动时长"],{"number":60})

    def test_bad_data_and_limits_fail_before_writes(self):
        self.keep.bad_detail=True
        with self.assertRaisesRegex(recovery.RecoveryError,"did not match"):
            recovery.recover(self.notion,self.keep,self.since,apply=True)
        self.keep.bad_detail=False
        self.keep.repeat_cursor=True
        with self.assertRaisesRegex(recovery.RecoveryError,"did not advance"):
            recovery.recover(self.notion,self.keep,self.since,apply=True)
        self.keep.repeat_cursor=False
        with self.assertRaisesRegex(recovery.RecoveryError,"record limit"):
            recovery.recover(self.notion,self.keep,self.since,apply=True,limit=0)
        self.assertEqual(self.notion.writes,[])

    def test_duplicate_readback_fails(self):
        original = self.notion.create
        def duplicate(**request):
            original(**request)
            self.notion.rows.append("new")
        self.notion.client.pages.create=duplicate
        with self.assertRaisesRegex(recovery.RecoveryError,"exactly one"):
            recovery.recover(self.notion,self.keep,self.since,apply=True)
