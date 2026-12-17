"""5 模块 CRUD 仓储、OOP 继承多态封装、SQLite 迁移与 Web REST API 测试。"""
from __future__ import annotations

import http.client
import json
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as cfg  # noqa: E402
import energy_sources as es  # noqa: E402
import history_db  # noqa: E402
import main as m  # noqa: E402
import notifier  # noqa: E402
import query_elec as qe  # noqa: E402
import query_gas as qg  # noqa: E402
import repositories as repo_mod  # noqa: E402
from web import server as web_server  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离本地 SQLite 与状态文件，确保测试绝不触碰真实 history.db / state.json。"""
    monkeypatch.setattr(history_db, "DB_FILE", tmp_path / "test_crud.db")
    monkeypatch.setattr(m, "STATE_FILE", tmp_path / "test_state.json")
    monkeypatch.setattr(m, "COOKIE_STORE", tmp_path / "test_cookies.json")


def _make_settings(tmp_path: Path, **overrides: str) -> cfg.Settings:
    env_file = tmp_path / ".env"
    base = {
        "CCB_USERID": "u_test",
        "CCB_SKEY": "skey_test",
        "CCB_ROOMID": "100-1--2-301",
        "CCB_ROOM_NAME": "测试宿舍",
        "ELEC_PRICE": "0.65",
        "WARN_THRESHOLD": "20",
        "CRITICAL_THRESHOLD": "5",
        "ELEC_SPIKE_THRESHOLD": "5",
        "PUSH_CHANNEL": "none",
        "GAS_SUBSID": "sub_test",
        "GAS_TOKEN": "tok_test",
        "GAS_WARN_THRESHOLD": "15",
    }
    base.update(overrides)
    env_file.write_text("\n".join(f"{k}={v}" for k, v in base.items()) + "\n", encoding="utf-8")
    with mock.patch.dict("os.environ", {}, clear=True):
        return cfg.load_settings(env_path=env_file)


def test_legacy_schema_migration_preserves_rows(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            ts TEXT NOT NULL,
            day TEXT NOT NULL,
            balance REAL NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            meter_reading TEXT NOT NULL DEFAULT '',
            UNIQUE(source, ts)
        );
        CREATE TABLE recharges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            ts TEXT NOT NULL,
            day TEXT NOT NULL,
            before_bal REAL NOT NULL,
            after_bal REAL NOT NULL,
            delta REAL NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            UNIQUE(source, ts)
        );
        INSERT INTO samples (source, ts, day, balance, unit) VALUES ('elec', '2026-12-01T08:00:00', '2026-12-01', 88.5, '度');
        INSERT INTO recharges (source, ts, day, before_bal, after_bal, delta, unit) VALUES ('gas', '2026-12-02T09:00:00', '2026-12-02', 10.0, 110.0, 100.0, '元');
        """
    )
    conn.commit()
    conn.close()

    history_db.init_db(legacy_db)

    mgr = repo_mod.DataManager(legacy_db)
    s_list = mgr.samples.list()
    r_list = mgr.recharges.list()
    assert s_list["total"] == 1
    assert s_list["items"][0]["note"] == ""
    assert s_list["items"][0]["balance"] == 88.5
    assert r_list["total"] == 1
    assert r_list["items"][0]["payer"] == ""
    assert r_list["items"][0]["delta"] == 100.0
    assert mgr.roommates.count() == 0
    assert mgr.alert_rules.count() == 0
    assert mgr.alert_logs.count() == 0


def test_sample_crud_and_tombstone_sync() -> None:
    repo = repo_mod.SampleRepository()
    ts1 = "2026-12-10T10:00:00+08:00"
    ts2 = "2026-12-10T12:00:00+08:00"

    created = repo.create({"source": "elec", "ts": ts1, "balance": 120.5, "note": "人工补录"})
    assert created.unit == "度"
    assert created.day == "2026-12-10"
    assert "电费采样" in created.display_label()

    with pytest.raises(repo_mod.DuplicateRecordError):
        repo.create({"source": "elec", "ts": ts1, "balance": 99.0})
    with pytest.raises(repo_mod.ValidationError):
        repo.create({"source": "water", "ts": ts2, "balance": 10.0})
    with pytest.raises(repo_mod.ValidationError):
        repo.create({"source": "gas", "ts": ts2, "balance": -1.0})

    gas_rec = repo.create({"source": "gas", "ts": ts2, "balance": 45.2, "meter_reading": "321.0"})
    assert gas_rec.unit == "元"

    listed = repo.list(keyword="补录", filters={"source": "elec", "start_day": "2026-12-01", "end_day": "2026-12-31"})
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == created.id
    assert listed["summary"]["total"] == 2
    assert listed["summary"]["elec_count"] == 1
    assert listed["summary"]["gas_count"] == 1

    # 修改时间戳时，旧时间戳应被写入墓碑防止 state.json 回填
    ts1_new = "2026-12-10T10:30:00+08:00"
    updated = repo.update(created.id, {"ts": ts1_new, "balance": 118.0, "note": "已校正"})
    assert updated.ts == ts1_new
    assert updated.balance == 118.0

    # 删除 gas 记录后，sync_from_state 不应将其复活，也不应复活旧 ts1
    removed = repo.delete(gas_rec.id)
    assert removed["deleted"] is True
    with pytest.raises(repo_mod.RecordNotFoundError):
        repo.get(gas_rec.id)

    synced = history_db.sync_from_state(
        {
            "history": [{"t": ts1, "bal": 120.5}, {"t": "2026-12-11T08:00:00+08:00", "bal": 110.0}],
            "gas_history": [{"t": ts2, "bal": 45.2}],
        }
    )
    assert synced["samples"] == 1
    all_ts = {(item["source"], item["ts"]) for item in repo.list()["items"]}
    assert ("elec", ts1) not in all_ts
    assert ("gas", ts2) not in all_ts
    assert ("elec", ts1_new) in all_ts
    assert ("elec", "2026-12-11T08:00:00+08:00") in all_ts

    # 重新手动创建同时间戳应清除墓碑并成功
    recreated = repo.create({"source": "gas", "ts": ts2, "balance": 46.0})
    assert recreated.balance == 46.0


def test_recharge_crud_auto_delta_and_tombstone() -> None:
    repo = repo_mod.RechargeRepository()
    r1 = repo.create({"source": "elec", "ts": "2026-12-12 09:00:00", "before_bal": 12.5, "after_bal": 112.5, "payer": "张三"})
    assert r1.delta == 100.0
    assert r1.unit == "度"

    r2 = repo.create({"source": "gas", "ts": "2026-12-13 10:00", "before_bal": 8.0, "delta": 50.0, "payer": "李四"})
    assert r2.after_bal == 58.0
    assert r2.unit == "元"

    with pytest.raises(repo_mod.ValidationError):
        repo.create({"source": "elec", "ts": "2026-12-14T10:00:00", "before_bal": 50.0, "after_bal": 40.0})

    # 修改 after_bal 且不传 delta 时自动重算 delta
    r1_upd = repo.update(r1.id, {"after_bal": 162.5, "note": "核对后补加 50 度"})
    assert r1_upd.delta == 150.0

    res = repo.list(keyword="张三")
    assert res["total"] == 1
    assert res["summary"]["elec_total"] == 150.0
    assert res["summary"]["gas_total"] == 50.0

    repo.delete(r2.id)
    history_db.sync_from_state(
        {"gas_recharges": [{"t": r2.ts, "before": 8.0, "after": 58.0, "delta": 50.0, "unit": "元"}]}
    )
    assert repo.count() == 1


def test_roommate_crud_and_summary() -> None:
    repo = repo_mod.RoommateRepository()
    with pytest.raises(repo_mod.ValidationError):
        repo.create({"name": "   "})
    with pytest.raises(repo_mod.ValidationError):
        repo.create({"name": "王五", "weight": 0})

    a = repo.create({"name": "张三", "bed_no": "1号床", "weight": 1.0, "is_active": True})
    b = repo.create({"name": "李四", "bed_no": "2号床", "weight": 0.5, "is_active": True})
    c = repo.create({"name": "王五", "bed_no": "3号床", "weight": 1.0, "is_active": False})

    active = repo.list(filters={"is_active": "1"})
    assert active["total"] == 2
    assert active["summary"]["total"] == 3
    assert active["summary"]["active_count"] == 2
    assert active["summary"]["active_weight"] == 1.5

    b_upd = repo.update(b.id, {"weight": 1.0, "contact": "wx_lisi"})
    assert b_upd.weight == 1.0
    assert b_upd.contact == "wx_lisi"
    assert repo.list(keyword="wx_lisi")["total"] == 1
    assert repo.list()["summary"]["active_weight"] == 2.0

    repo.delete(c.id)
    assert repo.count() == 2
    assert a.display_label() == "张三(1号床)"


def test_alert_rule_crud_and_channel_validation() -> None:
    repo = repo_mod.AlertRuleRepository()
    rule = repo.create(
        {
            "name": "电费低余额预警",
            "source": "elec",
            "metric": "balance",
            "comparator": "lt",
            "threshold": 20,
            "level": "low",
            "channel": "wecom，bark",
            "enabled": True,
        }
    )
    assert rule.channel == "wecom,bark"

    with pytest.raises(repo_mod.DuplicateRecordError):
        repo.create({"name": "电费低余额预警", "threshold": 10})
    with pytest.raises(repo_mod.ValidationError):
        repo.create({"name": "非法渠道", "threshold": 10, "channel": "sms"})
    with pytest.raises(repo_mod.ValidationError):
        repo.create({"name": "冲突渠道", "threshold": 10, "channel": "none,bark"})

    r2 = repo.create({"name": "电费告急", "threshold": 5, "level": "critical", "enabled": True})
    assert repo.list(filters={"level": "critical", "enabled": "1"})["total"] == 1

    r2_upd = repo.update(r2.id, {"enabled": False, "threshold": 3})
    assert r2_upd.enabled is False
    assert r2_upd.threshold == 3.0
    assert repo.list()["summary"]["critical_count"] == 0

    repo.delete(rule.id)
    assert repo.count() == 1


def test_alert_log_crud_and_resolve_lifecycle() -> None:
    repo = repo_mod.AlertLogRepository()
    log = repo.record_event(
        source="elec",
        level="critical",
        category="balance",
        title="宿舍电量告急",
        detail="剩余 3.20 度",
        occurred_at="2026-12-15T20:00:00",
    )
    assert log.status == "open"
    assert log.resolved_at == ""
    assert repo.list()["summary"]["urgent_open"] == 1

    resolved = repo.update(log.id, {"status": "resolved", "note": "已充值 100 元"})
    assert resolved.status == "resolved"
    assert resolved.resolved_at != ""
    assert repo.list()["summary"]["urgent_open"] == 0
    assert repo.list(filters={"status": "resolved", "category": "balance"})["total"] == 1

    reopened = repo.update(log.id, {"status": "open"})
    assert reopened.status == "open"
    assert reopened.resolved_at == ""

    repo.delete(log.id)
    assert repo.count() == 0


def test_data_manager_oop_and_overview() -> None:
    mgr = repo_mod.DataManager()
    assert set(mgr.resources) == {"samples", "recharges", "roommates", "alert_rules", "alert_logs"}
    for name in mgr.resources:
        r = mgr.get_repository(name)
        assert isinstance(r, repo_mod.BaseRepository)

    overview = mgr.overview()
    assert set(overview.keys()) == set(mgr.resources)
    assert all("summary" in info and "display_name" in info for info in overview.values())

    with pytest.raises(KeyError):
        mgr.get_repository("unknown_module")


def test_notifier_oop_polymorphism_and_dispatcher() -> None:
    push = cfg.PushSettings(
        channel="wecom,pushplus,serverchan,bark",
        channels=("wecom", "pushplus", "serverchan", "bark"),
        wecom_webhook="https://example.test/wecom",
        pushplus_token="pp_tok",
        serverchan_key="sc_key",
        bark_url="https://example.test/bark/",
    )
    for ch in ("wecom", "pushplus", "serverchan", "bark"):
        obj = notifier.create_notifier(ch)
        assert isinstance(obj, notifier.BaseNotifier)
        assert obj.is_configured(push) is True
        url, payload = obj.build_payload(push, "标题", "正文")
        assert url.startswith("https://")
        assert isinstance(payload, dict)

    with pytest.raises(ValueError):
        notifier.create_notifier("email")

    def fake_post(url: str, payload: dict) -> dict:
        if "pushplus" in url or "bark" in url:
            return {"code": 200}
        return {"errcode": 0, "code": 0}

    with mock.patch.object(notifier, "_post_json", side_effect=fake_post) as mp:
        disp = notifier.NotificationDispatcher()
        assert len(disp.active_notifiers(push)) == 4
        assert disp.dispatch(push, "测试", "内容") is True
        assert mp.call_count == 4

    # 渠道返回业务错误时多态校验抛 NotifyError
    with mock.patch.object(notifier, "_post_json", return_value={"errcode": 40001, "errmsg": "bad token"}):
        with pytest.raises(notifier.NotifyError):
            notifier.WeComNotifier().send(push, "t", "c")

    none_push = cfg.PushSettings(channel="none", channels=("none",))
    assert notifier.NotificationDispatcher().dispatch(none_push, "t", "c") is False


def test_energy_sources_oop_polymorphism(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    sources = es.create_sources(s, enabled_only=True)
    assert len(sources) == 2
    assert all(isinstance(src, es.BaseEnergySource) for src in sources)

    elec_src, gas_src = sources
    assert elec_src.evaluate_level(25.0) == "ok"
    assert elec_src.evaluate_level(10.0) == "low"
    assert elec_src.evaluate_level(3.0) == "critical"
    assert gas_src.evaluate_level(20.0) == "ok"
    assert gas_src.evaluate_level(10.0) == "low"

    with (
        mock.patch.object(qe, "query_balance", return_value=qe.QueryResult(12.34, "度", "r1", {})),
        mock.patch.object(qg, "query_gas", side_effect=qg.GasQueryError("timeout")),
    ):
        outcomes = dict(es.poll_all_sources(s))
        assert isinstance(outcomes["elec"], es.EnergyReading)
        assert "12.34 度" in elec_src.format_status(outcomes["elec"])
        assert "[low]" in elec_src.format_status(outcomes["elec"])
        assert isinstance(outcomes["gas"], qg.GasQueryError)


def test_main_logs_alert_events_to_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path)
    now = datetime(2026, 12, 16, 23, 35, 0, tzinfo=timezone(timedelta(hours=8)))
    monkeypatch.setattr(m, "_now", lambda _s: now)
    monkeypatch.setattr(m, "send_notification", lambda *a, **kw: True)

    # dry_run 不应写入 alert_logs
    with mock.patch.object(m, "query_balance", side_effect=qe.AuthExpiredError("expired")):
        assert m.fetch_and_update_elec(s, dry_run=True, notify=True)[0] == m.EXIT_AUTH_EXPIRED
        assert repo_mod.AlertLogRepository().count() == 0

        # 正式运行写入 1 条，冷却期内再次调用不重复写
        assert m.fetch_and_update_elec(s, dry_run=False, notify=True)[0] == m.EXIT_AUTH_EXPIRED
        assert m.fetch_and_update_elec(s, dry_run=False, notify=True)[0] == m.EXIT_AUTH_EXPIRED
        assert repo_mod.AlertLogRepository().count() == 1

    # 燃气维护窗口：首次进入记 1 条，持续维护期间不重复记
    with mock.patch.object(m, "query_gas", side_effect=qg.GasMaintenanceError("日结维护")):
        m.fetch_and_update_gas(s, dry_run=False, notify=True)
        m.fetch_and_update_gas(s, dry_run=False, notify=True)
    maint = repo_mod.AlertLogRepository().list(filters={"category": "maintenance"})
    assert maint["total"] == 1


def test_web_crud_rest_api_all_five_modules_and_csrf() -> None:
    httpd = web_server._PanelServer(("127.0.0.1", 0), web_server.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def req(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{port}"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(data))
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        return resp.status, json.loads(raw)

    cases = [
        ("samples", {"source": "elec", "ts": "2026-12-17T08:00:00", "balance": 66.6}, {"note": "改过"}, "note", "改过"),
        ("recharges", {"source": "elec", "ts": "2026-12-17T09:00:00", "before_bal": 10, "after_bal": 60}, {"payer": "小明"}, "payer", "小明"),
        ("roommates", {"name": "小红", "bed_no": "4号床"}, {"weight": 1.2}, "weight", 1.2),
        ("alert_rules", {"name": "燃气提醒", "source": "gas", "threshold": 15}, {"enabled": False}, "enabled", False),
        ("alert_logs", {"title": "手动巡检", "source": "system", "level": "info"}, {"status": "resolved"}, "status", "resolved"),
    ]

    try:
        # CSRF 拦截跨站 POST / PUT / DELETE
        for method, path in (("POST", "/api/crud/roommates"), ("PUT", "/api/crud/roommates/1"), ("DELETE", "/api/crud/roommates/1")):
            code, _ = req(method, path, {"name": "x"} if method != "DELETE" else None, {"Origin": "https://evil.example"})
            assert code == 403

        # 5 个模块全链路 POST -> GET -> GET/{id} -> PUT -> DELETE -> 404
        for resource, create_body, update_body, check_key, check_val in cases:
            code, created = req("POST", f"/api/crud/{resource}", create_body)
            assert code == 201, (resource, created)
            rid = created["item"]["id"]

            code, listed = req("GET", f"/api/crud/{resource}")
            assert code == 200 and listed["total"] == 1

            code, single = req("GET", f"/api/crud/{resource}/{rid}")
            assert code == 200 and single["item"]["id"] == rid

            code, updated = req("PUT", f"/api/crud/{resource}/{rid}", update_body)
            assert code == 200 and updated["item"][check_key] == check_val

            code, deleted = req("DELETE", f"/api/crud/{resource}/{rid}")
            assert code == 200 and deleted["deleted"] is True

            code, missing = req("GET", f"/api/crud/{resource}/{rid}")
            assert code == 404, missing

        # 概览、非法 ID、未知模块、重复冲突
        code, ov = req("GET", "/api/crud/overview")
        assert code == 200 and len(ov["modules"]) == 5

        assert req("GET", "/api/crud/samples/abc")[0] == 400
        assert req("GET", "/api/crud/samples/0")[0] == 400
        assert req("GET", "/api/crud/nope")[0] == 404

        assert req("POST", "/api/crud/alert_rules", {"name": "dup", "threshold": 1})[0] == 201
        assert req("POST", "/api/crud/alert_rules", {"name": "dup", "threshold": 2})[0] == 409
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_status_payload_reads_sqlite_archive_when_state_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _make_settings(tmp_path)
    monkeypatch.setattr(web_server, "load_settings", lambda: s)

    # SQLite 存有上月旧数据 + 同一小时连续 3 个相同值（应折叠中间点）+ 旧充值
    history_db.record_sample("elec", "2026-11-22T10:00:00+08:00", 500.0, unit="度")
    history_db.record_sample("elec", "2026-11-22T10:10:00+08:00", 500.0, unit="度")
    history_db.record_sample("elec", "2026-11-22T10:20:00+08:00", 500.0, unit="度")
    history_db.record_sample("elec", "2026-12-01T08:00:00+08:00", 400.0, unit="度")
    history_db.record_recharge("gas", "2026-12-01T22:00:00+08:00", 10.0, 140.0, 130.0, unit="元")

    # 模拟 state.json 被清空/截断，仅剩 12-17 最新两条
    m._save_state(
        {
            "last_balance": 350.0,
            "last_level": "ok",
            "history": [
                {"t": "2026-12-17T20:00:00+08:00", "bal": 355.0},
                {"t": "2026-12-17T21:00:00+08:00", "bal": 350.0},
            ],
            "gas_history": [{"t": "2026-12-17T20:00:00+08:00", "bal": 120.0}],
            "elec_recharges": [],
            "gas_recharges": [],
        }
    )

    payload = web_server._status_payload()
    elec_ts = [p["t"] for p in payload["history"]]
    assert elec_ts == [
        "2026-11-22T10:00:00+08:00",
        "2026-11-22T10:20:00+08:00",
        "2026-12-01T08:00:00+08:00",
        "2026-12-17T20:00:00+08:00",
        "2026-12-17T21:00:00+08:00",
    ]
    assert len(payload["gas_recharges"]) == 1
    assert payload["gas_recharges"][0]["delta"] == 130.0

    # 通过 CRUD 删除 state.json 中仍存在的那条采样与旧充值，下次 _status_payload 不应再出现
    s_repo = repo_mod.SampleRepository()
    target = next(it for it in s_repo.list(filters={"source": "elec"})["items"] if it["ts"] == "2026-12-17T20:00:00+08:00")
    s_repo.delete(target["id"])
    r_repo = repo_mod.RechargeRepository()
    r_repo.delete(r_repo.list()["items"][0]["id"])

    payload2 = web_server._status_payload()
    assert "2026-12-17T20:00:00+08:00" not in [p["t"] for p in payload2["history"]]
    assert payload2["gas_recharges"] == []
