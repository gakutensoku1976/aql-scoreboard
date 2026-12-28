import importlib

import pytest
from fastapi.testclient import TestClient


ADMIN = "admin-pw"
GAME, PW = "t1", "pass-t1"


def load_app(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN)
    monkeypatch.setenv("COOKIE_SECURE", "0")  # TestClient は http なので、Secure の Cookie は送られない
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    import app as app_module
    importlib.reload(app_module)
    return app_module


def admin_login(c):
    assert c.post("/admin/login", json={"password": ADMIN}).status_code == 200


def create(c, gid, pw, title=""):
    return c.post("/admin/api/games", json={"id": gid, "password": pw, "title": title})


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    return load_app(tmp_path, monkeypatch)


@pytest.fixture
def client(app_module):
    """管理者で試合 t1 を作り、t1 の入力画面にログインした状態。"""
    c = TestClient(app_module.app)
    admin_login(c)
    assert create(c, GAME, PW).status_code == 200
    assert c.post(f"/input/{GAME}/login", json={"password": PW}).status_code == 200
    return c


def post(c, gid=GAME, **body):
    return c.post(f"/input/{gid}/api/action", json=body)


def test_viewer_and_input_pages(client):
    assert client.get("/").status_code == 200
    assert client.get("/t1").status_code == 200
    assert client.get("/input/t1").status_code == 200
    assert 'id="through"' in client.get("/input/t1").text  # ログイン済みなら入力画面
    assert client.get("/nothing").status_code == 404
    assert client.get("/input/nothing").status_code == 404
    assert client.post("/input/nothing/api/action", json={"type": "through"}).status_code == 404


def test_action_updates_state_and_undo(client):
    v0 = client.get("/api/games/t1/state").json()["version"]
    r = post(client, type="correct", team=0, seat=2)
    assert r.status_code == 200
    s = client.get("/api/games/t1/state").json()
    assert s["teams"][0]["score"] == 2 and s["version"] != v0
    post(client, type="undo")
    assert client.get("/api/games/t1/state").json()["teams"][0]["score"] == 1
    assert post(client, type="undo").status_code == 409


def test_locked_seat_rejected(client):
    post(client, type="wrong", team=1, seat=0)
    post(client, type="wrong", team=1, seat=0)
    r = post(client, type="correct", team=1, seat=0)
    assert r.status_code == 409 and "封鎖" in r.json()["detail"]


def test_rename_and_reset_keeps_names(client):
    post(client, type="rename", names=["QUAPS", "  "])
    post(client, type="correct", team=0, seat=0)
    post(client, type="reset")
    s = client.get("/input/t1/api/state").json()
    assert [t["name"] for t in s["teams"]] == ["QUAPS", "チームB"]
    assert s["question"] == 0 and s["log"] == []


def test_reset_keeps_roster(client):
    players = [["永田", ""], ["", ""], ["", ""], ["", ""], ["", "佐藤"]]
    assert post(client, type="roster", team=0, players=players).status_code == 200
    post(client, type="correct", team=0, seat=4)
    post(client, type="reset")
    s = client.get("/api/games/t1/state").json()
    assert [seat["players"] for seat in s["teams"][0]["seats"]] == players
    assert s["teams"][0]["score"] == 1


def test_roster_too_long_rejected(client):
    r = post(client, type="roster", team=0, players=[["とても長すぎる名", ""]] + [["", ""]] * 4)
    assert r.status_code == 409


def test_display_default_off_and_toggle(client):
    post(client, type="correct", team=0, seat=0)
    post(client, type="through")
    # 既定はどちらも表示しない。閲覧用 API の応答からも外れる
    v = client.get("/api/games/t1/state").json()
    assert "question" not in v and "max_questions" not in v and "log" not in v
    full = client.get("/input/t1/api/state").json()
    assert full["question"] == 2 and len(full["log"]) == 2  # 入力画面には残る
    assert full["display"] == {"show_question": False, "show_log": False,
                               "guide": {"show": False, "match": "", "rooms": ["", ""], "opponents": ["", ""]}}

    post(client, type="display", show_question=True, show_log=True)
    v = client.get("/api/games/t1/state").json()
    assert v["question"] == 2 and v["log"][0]["q"] == 1

    r = post(client, type="display", show_question=False)
    assert r.status_code == 200 and r.json()["question"] == 2
    v = client.get("/api/games/t1/state").json()
    assert "question" not in v and "max_questions" not in v
    assert all("q" not in e for e in v["log"])  # 問題数を出さないときは記録の問題番号も外す

    post(client, type="display", show_log=False)
    v = client.get("/api/games/t1/state").json()
    assert "log" not in v and "question" not in v


def test_display_change_bumps_version_and_survives_undo_reset(client):
    v0 = client.get("/api/games/t1/state").json()["version"]
    post(client, type="display", show_log=True)
    v1 = client.get("/api/games/t1/state").json()["version"]
    assert v1 != v0  # 閲覧画面が再描画されるように版が変わる
    post(client, type="correct", team=1, seat=1)
    post(client, type="undo")
    post(client, type="reset")
    assert client.get("/input/t1/api/state").json()["display"]["show_log"] is True


def test_next_room_guide_show_hide(client):
    v0 = client.get("/api/games/t1/state").json()
    assert v0["display"]["guide"] == {"show": False}
    # 部屋が1つも無いと表示できない
    r = post(client, type="guide", guide_show=True, guide_match="第5試合", guide_rooms=["", " "], guide_opponents=["", ""])
    assert r.status_code == 409
    # 1行にそろえ、長すぎる値は切る
    r = post(client, type="guide", guide_show=True, guide_match=" 第5試合\n", guide_rooms=["305会議室", ""],
             guide_opponents=["向陽高校", "x" * 50])
    assert r.status_code == 200
    g = client.get("/api/games/t1/state").json()["display"]["guide"]
    assert g == {"show": True, "match": "第5試合", "rooms": ["305会議室", ""], "opponents": ["向陽高校", "x" * 30]}
    assert client.get("/api/games/t1/state").json()["version"] != v0["version"]  # 閲覧画面が描き直す
    # 「1つ取り消す」・リセットでは消えない
    post(client, type="correct", team=0, seat=0)
    post(client, type="undo")
    post(client, type="reset")
    assert client.get("/api/games/t1/state").json()["display"]["guide"]["show"] is True
    # 消すと、閲覧用の応答には中身を入れない（入力画面には残る）
    assert post(client, type="guide", guide_show=False).status_code == 200
    assert client.get("/api/games/t1/state").json()["display"]["guide"] == {"show": False}
    full = client.get("/input/t1/api/state").json()["display"]["guide"]
    assert full["show"] is False and full["rooms"] == ["305会議室", ""]
    # 案内の要素数は2つだけ
    assert post(client, type="guide", guide_show=True, guide_rooms=["a"], guide_opponents=None).status_code == 409


def test_next_room_guide_requires_login(app_module, client):
    other = TestClient(app_module.app)
    assert other.post("/input/t1/api/action", json={"type": "guide", "guide_show": True, "guide_rooms": ["x", ""]}).status_code == 401


def test_viewer_has_guide_overlay(client):
    assert 'class="guide"' in client.get("/t1").text
    assert 'id="guide_toggle"' in client.get("/input/t1").text


def test_full_state_requires_login(app_module, client):
    other = TestClient(app_module.app)
    assert other.get("/input/t1/api/state").status_code == 401
    assert other.get("/input/t1/api/export").status_code == 401
    assert other.post("/input/t1/api/action", json={"type": "through"}).status_code == 401
    assert 'id="through"' not in other.get("/input/t1").text  # ログイン画面
    assert other.get("/api/games/t1/state").status_code == 200  # 閲覧は認証なし


def test_title_shown_to_viewer_and_kept_on_reset(client):
    post(client, type="rename", title="503会議室 第2試合", names=["", ""])
    post(client, type="correct", team=0, seat=0)
    post(client, type="reset")
    v = client.get("/api/games/t1/state").json()
    assert v["title"] == "503会議室 第2試合"
    assert [t["name"] for t in v["teams"]] == ["チームA", "チームB"]


def test_responses_require_revalidation(client):
    for url in ("/", "/t1", "/input/t1", "/static/board.js", "/api/games/t1/state"):
        assert client.get(url).headers["cache-control"] == "no-cache"


def test_targets_action_undo_and_reset(client):
    r = post(client, type="targets", custom_target=True, targets=[300, 150])
    assert r.status_code == 200
    v = client.get("/api/games/t1/state").json()
    assert v["custom_target"] is True and [t["target"] for t in v["teams"]] == [300, 150]
    post(client, type="correct", team=0, seat=0)
    post(client, type="reset")  # リセットしても勝利点の設定は残る
    v = client.get("/api/games/t1/state").json()
    assert v["custom_target"] is True and [t["target"] for t in v["teams"]] == [300, 150]
    post(client, type="targets", custom_target=True, targets=[400, 150])
    post(client, type="undo")  # 取り消しで変更前に戻る
    assert [t["target"] for t in client.get("/api/games/t1/state").json()["teams"]] == [300, 150]


def test_targets_rejected_with_message(client):
    for _ in range(3):
        post(client, type="correct", team=1, seat=0)  # B = 4
    r = post(client, type="targets", custom_target=True, targets=[200, 4])
    assert r.status_code == 409 and "現在の得点（4点）" in r.json()["detail"]
    assert client.get("/api/games/t1/state").json()["custom_target"] is False


def _full_state(client):
    return client.get("/input/t1/api/state").json()


def test_judgements_get_time_and_scores_but_settings_do_not(client):
    post(client, type="rename", title="第1試合", names=["A", "B"])
    post(client, type="correct", team=0, seat=1)
    post(client, type="wrong", team=1, seat=0)
    post(client, type="through")
    post(client, type="targets", custom_target=True, targets=[300, 200])
    log = client.get("/input/t1/api/export").json()["log"]
    assert [e["kind"] for e in log] == ["correct", "wrong", "through"]
    assert all(e["at"].endswith("+09:00") for e in log)
    assert [e["scores"] for e in log] == [[2, 1], [2, 1], [2, 1]]


def test_export_contents(client):
    post(client, type="rename", title="503会議室 第2試合", names=["中日", "西武"])
    post(client, type="roster", team=0, players=[["彦野", "仁村"], ["立浪", ""], ["", ""], ["", ""], ["", ""]])
    post(client, type="targets", custom_target=True, targets=[300, 150])
    for _ in range(7):
        post(client, type="correct", team=0, seat=0)
    for _ in range(7):
        post(client, type="through")
    post(client, type="wrong", team=1, seat=2)
    post(client, type="wrong", team=1, seat=2)
    r = client.get("/input/t1/api/export")
    assert r.status_code == 200
    assert 'attachment; filename="aql_record_t1_' in r.headers["content-disposition"]
    d = r.json()
    assert d["format"] == "aql-scoreboard-record" and d["format_version"] == 1 and d["game_id"] == "t1"
    assert d["exported_at"].endswith("+09:00")
    assert d["title"] == "503会議室 第2試合"
    assert d["rules"] == {"max_questions": 40, "no_question_limit": False, "custom_target": True, "targets": [300, 150]}
    assert d["question"] == 16 and d["result"] is None
    a, b = d["teams"]
    assert (a["name"], a["score"], a["product"], a["target"]) == ("中日", 8, 8, 300)
    assert a["seats"][0] == {"seat": 1, "players": ["彦野", "仁村"], "score": 8, "cross": 0, "locked": False, "reach": False, "vacant": False}
    assert a["seats"][1]["players"] == ["立浪"] and a["seats"][2]["players"] == []
    assert b["seats"][2]["locked"] is True and b["seats"][2]["cross"] == 2
    assert len(d["log"]) == 16  # 画面の12件制限を受けず全件
    first = d["log"][0]
    assert (first["q"], first["kind"], first["team_name"], first["seat"], first["players"]) == (1, "correct", "中日", 1, ["彦野", "仁村"])
    assert "team" not in d["log"][7]  # スルーにはチーム・枠がない


def test_export_result_and_undo_reset(client):
    post(client, type="targets", custom_target=True, targets=[3, 200])
    post(client, type="correct", team=0, seat=0)
    post(client, type="correct", team=0, seat=0)  # 3点で勝利
    d = client.get("/input/t1/api/export").json()
    assert d["result"] == {"winner": 0, "winner_name": "チームA", "reason": "勝利点到達"}
    post(client, type="undo")
    assert len(client.get("/input/t1/api/export").json()["log"]) == 1  # 取り消した判定は残らない
    post(client, type="reset")
    d = client.get("/input/t1/api/export").json()
    assert d["log"] == [] and d["rules"]["targets"] == [3, 200]


def test_old_log_entries_export(app_module):
    st = app_module.game.correct(app_module.game.new_state(), 0, 0)  # 時刻・得点のない古い形式の記録
    entry = app_module.export_record(st, app_module.now_jst())["log"][0]
    assert entry["at"] is None and entry["scores"] is None


def test_question_limit_option_action_undo_reset_export(client):
    r = post(client, type="question_limit", no_question_limit=True)
    assert r.status_code == 200 and r.json()["no_question_limit"] is True
    assert client.get("/api/games/t1/state").json()["no_question_limit"] is True
    post(client, type="through")
    post(client, type="reset")  # リセットしても残る
    assert _full_state(client)["no_question_limit"] is True
    assert client.get("/input/t1/api/export").json()["rules"]["no_question_limit"] is True
    post(client, type="question_limit", no_question_limit=False)
    post(client, type="undo")  # 取り消しで ON に戻る
    assert _full_state(client)["no_question_limit"] is True


def test_roster_accepts_six_fullwidth_chars(client):
    r = post(client, type="roster", team=0, players=[["寿限無寿限無", "abcdefghijkl"]] + [["", ""]] * 4)
    assert r.status_code == 200
    assert r.json()["teams"][0]["seats"][0]["players"] == ["寿限無寿限無", "abcdefghijkl"]


def test_vacant_roster_action_reset_undo_export(client):
    names = [["", ""]] * 5
    vac = [False, False, False, True, True]
    assert post(client, type="roster", team=1, players=names, vacant=vac).status_code == 200
    s = client.get("/api/games/t1/state").json()
    assert [x["vacant"] for x in s["teams"][1]["seats"]] == vac
    assert not any(x["vacant"] for x in s["teams"][0]["seats"])
    assert post(client, type="correct", team=1, seat=3).status_code == 409
    post(client, type="correct", team=1, seat=0)
    r = post(client, type="roster", team=1, players=names, vacant=[False] * 5)
    assert r.status_code == 409 and "試合開始前" in r.json()["detail"]
    d = client.get("/input/t1/api/export").json()
    assert [x["vacant"] for x in d["teams"][1]["seats"]] == vac
    post(client, type="reset")
    s = client.get("/input/t1/api/state").json()
    assert [x["vacant"] for x in s["teams"][1]["seats"]] == vac and s["question"] == 0
    post(client, type="roster", team=1, players=names, vacant=[False] * 5)
    post(client, type="undo")
    assert [x["vacant"] for x in client.get("/api/games/t1/state").json()["teams"][1]["seats"]] == vac


# ===== 複数試合・ログイン =====

def test_input_login_wrong_password_and_throttle(app_module, client):
    other = TestClient(app_module.app)
    for _ in range(app_module.MAX_FAILURES):
        assert other.post("/input/t1/login", json={"password": "wrong"}).status_code == 401
    # 続けて間違えたら、正しいパスワードでもしばらく受け付けない
    assert other.post("/input/t1/login", json={"password": PW}).status_code == 429
    app_module._failures.clear()
    assert other.post("/input/t1/login", json={"password": PW}).status_code == 200
    assert other.get("/input/t1/api/state").status_code == 200
    assert other.post("/input/t1/logout").status_code == 200
    assert other.get("/input/t1/api/state").status_code == 401


def test_admin_required(app_module):
    c = TestClient(app_module.app)
    assert "管理者パスワード" in c.get("/admin").text  # ログイン画面
    assert c.get("/admin/api/games").status_code == 401
    assert create(c, "x1", "pass").status_code == 401
    assert c.delete("/admin/api/games/x1").status_code == 401
    assert c.post("/admin/login", json={"password": "nope"}).status_code == 401
    admin_login(c)
    assert "試合の作成" in c.get("/admin").text
    assert c.get("/admin/api/games").json() == {"games": []}
    c.post("/admin/logout")
    assert c.get("/admin/api/games").status_code == 401


def test_admin_disabled_without_password(tmp_path, monkeypatch):
    m = load_app(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "ADMIN_PASSWORD", "")
    c = TestClient(m.app)
    assert c.get("/admin").status_code == 503
    assert c.post("/admin/login", json={"password": ""}).status_code == 503


def test_game_id_validation(client):
    for bad in ("", "a b", "日本語", "x" * 33, "a/b"):
        r = create(client, bad, "pass")
        assert r.status_code in (409, 404, 405), bad
    for word in ("admin", "INPUT", "static", "api"):
        assert "使えません" in create(client, word, "pass").json()["detail"]
    assert "すでに" in create(client, "T1", "pass").json()["detail"]  # 大文字は小文字にそろえる
    assert "パスワード" in create(client, "t2", "abc").json()["detail"]
    r = create(client, "Room_A-2", "pass", "第2試合")
    assert r.status_code == 200 and r.json()["id"] == "room_a-2"
    assert client.get("/api/games/room_a-2/state").json()["title"] == "第2試合"
    assert client.get("/ROOM_A-2").status_code == 200


def test_games_are_independent(app_module, client):
    create(client, "t2", "pass-t2")
    assert post(client, gid="t2", type="through").status_code == 401  # t1 のログインでは t2 に書けない
    assert client.post("/input/t2/login", json={"password": PW}).status_code == 401
    assert client.post("/input/t2/login", json={"password": "pass-t2"}).status_code == 200
    post(client, type="correct", team=0, seat=0)
    post(client, gid="t2", type="wrong", team=1, seat=1)
    post(client, gid="t2", type="display", show_log=True)
    a = client.get("/api/games/t1/state").json()
    b = client.get("/api/games/t2/state").json()
    assert a["teams"][0]["score"] == 2 and b["teams"][0]["score"] == 1
    assert b["teams"][1]["seats"][1]["cross"] == 1 and a["teams"][1]["seats"][1]["cross"] == 0
    assert "log" not in a and "log" in b
    post(client, type="undo")
    post(client, gid="t2", type="through")
    post(client, type="reset")
    assert client.get("/input/t2/api/state").json()["question"] == 2
    games = {g["id"]: g for g in client.get("/admin/api/games").json()["games"]}
    assert games["t2"]["question"] == 2 and games["t1"]["question"] == 0


def test_delete_game_and_recreate_invalidates_login(app_module, client):
    post(client, type="correct", team=0, seat=0)
    assert client.delete("/admin/api/games/t1").status_code == 200
    assert client.delete("/admin/api/games/t1").status_code == 404
    assert client.get("/api/games/t1/state").status_code == 404
    assert client.get("/t1").status_code == 404
    assert post(client, type="through").status_code == 404
    create(client, "t1", PW)  # 同じIDとパスワードで作り直しても、古いログインは通らない
    assert post(client, type="through").status_code == 401
    s = client.get("/api/games/t1/state").json()
    assert s["teams"][0]["score"] == 1  # 前の試合の状態は残らない
    assert {g["id"]: g for g in client.get("/admin/api/games").json()["games"]}["t1"]["question"] == 0


def test_login_survives_restart_and_expires(tmp_path, monkeypatch, app_module, client):
    m = load_app(tmp_path, monkeypatch)  # 再起動（署名鍵は DB に保存されている）
    c2 = TestClient(m.app, cookies=dict(client.cookies))
    assert c2.get("/input/t1/api/state").status_code == 200
    real = m.time.time
    monkeypatch.setattr(m.time, "time", lambda: real() + m.SESSION_SECONDS + 1)
    assert c2.get("/input/t1/api/state").status_code == 401


def test_legacy_single_game_db_is_kept_aside(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE states (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)")
    conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK (id = 1), rev INTEGER NOT NULL, body TEXT NOT NULL)")
    conn.execute("INSERT INTO states (body) VALUES ('{}')")
    conn.commit()
    conn.close()
    m = load_app(tmp_path, monkeypatch)
    c = TestClient(m.app)
    admin_login(c)
    assert create(c, "a", "pass").status_code == 200
    conn = sqlite3.connect(db)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"legacy_states", "legacy_settings", "games", "states", "settings"} <= names
    assert conn.execute("SELECT COUNT(*) FROM legacy_states").fetchone()[0] == 1


def test_viewer_has_qr_menu_and_library(client):
    html = client.get("/t1").text
    assert 'id="qr"' in html and "QRコードを表示" in html
    assert 'src="static/vendor/qrcode-generator-2.0.4.js"' in html
    assert client.get("/static/vendor/qrcode-generator-2.0.4.js").status_code == 200


def test_input_has_viewer_qr_button(client):
    html = client.get("/input/t1").text
    assert html.index('id="qr"') < html.index('id="export"')  # 「記録をダウンロード」の左
    assert "表示画面QRコード" in html
    assert 'src="../static/vendor/qrcode-generator-2.0.4.js"' in html


# ===== 出題者の入口（合言葉で試合を作る）・末尾の / =====

def user_create(c, code, gid="u1", pw="pass-u1", title=""):
    return c.post("/input", json={"code": code, "id": gid, "password": pw, "title": title})


def test_input_entry_page(app_module):
    c = TestClient(app_module.app)
    r = c.get("/input")
    assert r.status_code == 200 and "新しい試合を作る" in r.text and 'href="static/board.css"' in r.text


def test_user_create_requires_code(app_module, client):
    other = TestClient(app_module.app)
    r = user_create(other, "anything")
    assert r.status_code == 403 and "受け付けていません" in r.json()["detail"]  # 合言葉が未設定
    assert client.put("/admin/api/create-code", json={"code": "abc"}).status_code == 409  # 短すぎる
    st = client.put("/admin/api/create-code", json={"code": "aql-2026"}).json()
    assert st["set"] is True and st["updated_at"].endswith("+09:00")
    assert user_create(other, "wrong").status_code == 401
    r = user_create(other, "aql-2026", gid="U1", title="第1試合")
    assert r.status_code == 200 and r.json() == {"id": "u1"}
    # 作った人はそのまま入力画面にログインしている
    assert other.get("/input/u1/api/state").json()["title"] == "第1試合"
    assert other.post("/input/u1/api/action", json={"type": "through"}).status_code == 200
    # 管理者の一覧で作成者が分かる
    games = {g["id"]: g for g in client.get("/admin/api/games").json()["games"]}
    assert games["u1"]["created_by"] == "input" and games["t1"]["created_by"] == "admin"
    # ID の規則・重複は管理者と同じ
    assert "すでに" in user_create(other, "aql-2026", gid="t1").json()["detail"]
    assert "使えません" in user_create(other, "aql-2026", gid="admin").json()["detail"]
    # 受け付けを止めると作れない（作成済みの試合は残る）
    assert client.delete("/admin/api/create-code").json()["set"] is False
    assert user_create(other, "aql-2026", gid="u2").status_code == 403
    assert other.get("/api/games/u1/state").status_code == 200


def test_create_code_admin_only_and_throttle(app_module, client):
    other = TestClient(app_module.app)
    assert other.get("/admin/api/create-code").status_code == 401
    assert other.put("/admin/api/create-code", json={"code": "abcd"}).status_code == 401
    assert other.delete("/admin/api/create-code").status_code == 401
    client.put("/admin/api/create-code", json={"code": "right-code"})
    for _ in range(app_module.MAX_FAILURES):
        assert user_create(other, "wrong").status_code == 401
    assert user_create(other, "right-code").status_code == 429


def test_user_create_limit(app_module, client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_GAMES", 2)
    client.put("/admin/api/create-code", json={"code": "aql-2026"})
    other = TestClient(app_module.app)
    assert user_create(other, "aql-2026", gid="u1").status_code == 200  # t1 と合わせて2件
    r = user_create(other, "aql-2026", gid="u2")
    assert r.status_code == 409 and "上限" in r.json()["detail"]
    assert create(client, "a2", "pass").status_code == 200  # 管理者は上限に関係なく作れる


def test_old_games_table_gets_created_by(tmp_path, monkeypatch):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE games (id TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL)")
    conn.execute("INSERT INTO games VALUES ('old', 'scrypt$00$00', '2026-10-05T00:00:00+09:00')")
    conn.commit()
    conn.close()
    m = load_app(tmp_path, monkeypatch)
    assert [(g["id"], g["created_by"]) for g in m.list_games()] == [("old", "admin")]


def test_trailing_slash_redirects_relatively(client):
    # /score の下で動いても外へ出ないよう、転送先は相対パス
    for path, loc in (("/input/", "../input"), ("/t1/", "../t1"), ("/input/t1/", "../t1"),
                      ("/admin//", "../../admin"), ("/t1/?x=1", "../t1?x=1")):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == loc, path
    assert client.get("/input/", follow_redirects=True).url.path == "/input"
    assert client.post("/input/t1/api/action/", json={"type": "through"}).status_code == 404  # POST は転送しない


def test_manual_page_and_links(app_module, client):
    other = TestClient(app_module.app)
    r = other.get("/manual")
    assert r.status_code == 200 and "マニュアル" in r.text and 'href="static/board.css"' in r.text
    assert "admin" not in r.text and "管理者" not in r.text  # 利用者向けなので管理者画面には触れない
    assert 'href="manual"' in other.get("/input").text  # 出題者の入口から
    assert 'href="../static/../manual"' in other.get("/input/t1").text  # 未ログインのログイン画面から
    assert 'href="../manual"' in client.get("/input/t1").text  # 入力画面から
    assert "使えません" in create(client, "manual", "pass").json()["detail"]


# ===== 最終得点入力日時（管理者画面の一覧） =====

def _last_input(client, gid="t1"):
    return {g["id"]: g for g in client.get("/admin/api/games").json()["games"]}[gid]["last_input_at"]


def test_last_input_at_updates_on_judgements_only(client):
    assert _last_input(client) is None  # 作成直後は入力なし
    post(client, type="rename", title="第1試合", names=["", ""])
    post(client, type="display", show_log=True)
    assert _last_input(client) is None  # 設定の変更は得点の入力ではない
    post(client, type="correct", team=0, seat=0)
    first = _last_input(client)
    assert first and first.endswith("+09:00")
    assert first == client.get("/input/t1/api/export").json()["log"][-1]["at"]
    for kind in ({"type": "wrong", "team": 1, "seat": 0}, {"type": "through"}):
        post(client, **kind)
        assert _last_input(client) >= first


def test_last_input_at_kept_on_undo_and_reset(client):
    post(client, type="correct", team=0, seat=0)
    t = _last_input(client)
    post(client, type="undo")
    post(client, type="reset")
    assert _last_input(client) == t  # 取り消し・リセットでは戻さない（最後に使われた時刻）
    assert post(client, type="correct", team=0, seat=0).status_code == 200
    assert _last_input(client) >= t  # リセット後の入力で新しくなる


def test_last_input_at_rejected_judgement_does_not_count(client):
    post(client, type="wrong", team=1, seat=0)
    post(client, type="wrong", team=1, seat=0)
    t = _last_input(client)
    assert post(client, type="correct", team=1, seat=0).status_code == 409  # 封鎖中の枠
    assert _last_input(client) == t


def test_last_input_at_filled_for_existing_games(tmp_path, monkeypatch):
    import json as _json
    import sqlite3
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE games (id TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT 'admin')")
    conn.execute("CREATE TABLE states (id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT NOT NULL, body TEXT NOT NULL)")
    for gid, log in (("used", [{"q": 1, "kind": "through", "at": "2026-10-05T10:00:00+09:00"},
                               {"q": 2, "kind": "through", "at": "2026-10-05T10:01:00+09:00"}]),
                     ("unused", []), ("old", [{"q": 1, "kind": "through"}])):
        conn.execute("INSERT INTO games (id, pw_hash, created_at) VALUES (?, 'scrypt$00$00', '2026-10-05T09:00:00+09:00')", (gid,))
        conn.execute("INSERT INTO states (game_id, body) VALUES (?, ?)", (gid, _json.dumps({"log": log})))
    conn.commit()
    conn.close()
    m = load_app(tmp_path, monkeypatch)
    with m._conn() as c:
        got = dict(c.execute("SELECT id, last_input_at FROM games").fetchall())
    assert got == {"used": "2026-10-05T10:01:00+09:00", "unused": None, "old": None}


def test_admin_page_has_sort_and_last_input_column(client):
    html = client.get("/admin").text
    assert "最終得点入力が古い順" in html and "<th>最終得点入力</th>" in html


def test_last_judged_seat_in_viewer_even_when_log_hidden(client):
    assert client.get("/api/games/t1/state").json()["last"] is None
    post(client, type="correct", team=1, seat=3)
    v = client.get("/api/games/t1/state").json()
    assert "log" not in v and v["last"] == {"team": 1, "seat": 3, "kind": "correct"}  # 判定の記録を出さない設定でも強調は出す
    post(client, type="wrong", team=0, seat=0)
    assert client.get("/api/games/t1/state").json()["last"] == {"team": 0, "seat": 0, "kind": "wrong"}
    post(client, type="undo")  # 取り消すと1つ前の判定の枠に戻る
    assert client.get("/api/games/t1/state").json()["last"] == {"team": 1, "seat": 3, "kind": "correct"}
    post(client, type="through")
    assert client.get("/api/games/t1/state").json()["last"] is None
    post(client, type="correct", team=0, seat=1)
    post(client, type="reset")
    assert client.get("/input/t1/api/state").json()["last"] is None


# ===== 接続元ごとの失敗制限・Secure Cookie・安全用ヘッダ =====

def _xff(ip):
    # 本番の X-Forwarded-For は「利用者, CloudFront」で届き、さらに nginx が接続元として加わる（TRUSTED_PROXIES=2）
    return {"X-Forwarded-For": f"{ip}, 130.176.0.1"}


def test_lockout_is_per_client_ip(app_module, client, monkeypatch):
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", 2)
    c = TestClient(app_module.app)
    for _ in range(app_module.MAX_FAILURES):
        assert c.post("/input/t1/login", json={"password": "bad"}, headers=_xff("203.0.113.9")).status_code == 401
    assert c.post("/input/t1/login", json={"password": PW}, headers=_xff("203.0.113.9")).status_code == 429
    # 別の接続元の正しい出題者は締め出されない
    assert c.post("/input/t1/login", json={"password": PW}, headers=_xff("198.51.100.7")).status_code == 200
    # 先頭に別の IP を書いて偽っても、CloudFront が足した本当の接続元で数える
    spoof = {"X-Forwarded-For": "198.51.100.7, 203.0.113.9, 130.176.0.1"}
    assert c.post("/input/t1/login", json={"password": PW}, headers=spoof).status_code == 429


def test_create_and_admin_lockout_per_ip(app_module, client, monkeypatch):
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", 2)
    client.put("/admin/api/create-code", json={"code": "right-code"})
    c = TestClient(app_module.app)
    for _ in range(app_module.MAX_FAILURES):
        c.post("/input", json={"code": "wrong", "id": "u1", "password": "pass"}, headers=_xff("203.0.113.9"))
        c.post("/admin/login", json={"password": "wrong"}, headers=_xff("203.0.113.9"))
    assert c.post("/input", json={"code": "right-code", "id": "u1", "password": "pass"}, headers=_xff("203.0.113.9")).status_code == 429
    assert c.post("/admin/login", json={"password": ADMIN}, headers=_xff("203.0.113.9")).status_code == 429
    assert c.post("/input", json={"code": "right-code", "id": "u1", "password": "pass"}, headers=_xff("198.51.100.7")).status_code == 200
    assert c.post("/admin/login", json={"password": ADMIN}, headers=_xff("198.51.100.7")).status_code == 200


def test_lockout_holds_under_concurrent_attempts(app_module, client, monkeypatch):
    # 照合の前に数えるので、同時に送っても照合まで進むのは MAX_FAILURES 回だけ
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", 2)
    from concurrent.futures import ThreadPoolExecutor

    def attempt(_):
        return TestClient(app_module.app).post("/input/t1/login", json={"password": "bad"}, headers=_xff("203.0.113.9")).status_code
    with ThreadPoolExecutor(max_workers=16) as ex:
        codes = list(ex.map(attempt, range(32)))
    assert codes.count(401) == app_module.MAX_FAILURES and codes.count(429) == 32 - app_module.MAX_FAILURES


def test_lockout_groups_ipv6_by_64_and_escalates(app_module, client, monkeypatch):
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", 2)
    c = TestClient(app_module.app)
    now = [1000.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: now[0])
    for i in range(app_module.MAX_FAILURES):  # 同じ /64 の中でアドレスを替えても同じ接続元
        assert c.post("/input/t1/login", json={"password": "bad"}, headers=_xff(f"2001:db8:1:2::{i + 1}")).status_code == 401
    assert c.post("/input/t1/login", json={"password": PW}, headers=_xff("2001:db8:1:2::ff")).status_code == 429
    assert c.post("/input/t1/login", json={"password": PW}, headers=_xff("2001:db8:1:3::1")).status_code == 200  # 別の /64
    # 止める時間は繰り返すたびに倍になる（30秒 → 60秒）
    now[0] += app_module.LOCK_SECONDS + 1
    for _ in range(app_module.MAX_FAILURES):
        assert c.post("/input/t1/login", json={"password": "bad"}, headers=_xff("2001:db8:1:2::1")).status_code == 401
    now[0] += app_module.LOCK_SECONDS + 1
    assert c.post("/input/t1/login", json={"password": PW}, headers=_xff("2001:db8:1:2::1")).status_code == 429
    now[0] += app_module.LOCK_SECONDS
    assert c.post("/input/t1/login", json={"password": PW}, headers=_xff("2001:db8:1:2::1")).status_code == 200
    # 成功すると、その接続元の記録は消える
    assert not [k for k in app_module._failures if k.endswith("2001:db8:1:2::/64")]


def test_per_game_failure_budget_across_sources(app_module, client, monkeypatch):
    # 接続元を替えながらの総当たりは、試合ごとの上限で止める。ログイン済みの端末はそのまま使える
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", 2)
    monkeypatch.setattr(app_module, "TARGET_FAILURES", 8)
    c = TestClient(app_module.app)
    for i in range(8):
        assert c.post("/input/t1/login", json={"password": "bad"}, headers=_xff(f"203.0.113.{i + 1}")).status_code == 401
    r = c.post("/input/t1/login", json={"password": PW}, headers=_xff("198.51.100.7"))
    assert r.status_code == 429 and "受け付けを止めて" in r.json()["detail"]
    assert client.get("/input/t1/api/state").status_code == 200  # ログイン済みの端末
    admin = TestClient(app_module.app)  # 別の試合には影響しない
    admin_login(admin)
    assert create(admin, "t2", "pass-t2").status_code == 200
    assert c.post("/input/t2/login", json={"password": "pass-t2"}, headers=_xff("198.51.100.7")).status_code == 200


def test_long_password_is_not_hashed_and_scrypt_is_bounded(app_module, client, monkeypatch):
    calls = []
    real = app_module.hashlib.scrypt
    monkeypatch.setattr(app_module.hashlib, "scrypt", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert client.post("/input/t1/login", json={"password": "x" * 1000}).status_code == 401
    assert client.post("/input/t1/login", json={"password": "x" * 100000}).status_code == 422
    assert calls == []  # 登録できない長さは照合しない
    # 照合の枠がすべて使われていて空かなければ「混雑中」
    monkeypatch.setattr(app_module, "SCRYPT_WAIT", 0.01)
    for _ in range(app_module.SCRYPT_SLOTS):
        app_module._scrypt_slots.acquire()
    try:
        for _ in range(app_module.MAX_FAILURES + 1):
            assert client.post("/input/t1/login", json={"password": "bad"}).status_code == 503
    finally:
        for _ in range(app_module.SCRYPT_SLOTS):
            app_module._scrypt_slots.release()
    # 混雑で照合まで進まなかった試行は数えない（混雑中に正しい出題者が締め出されない）
    assert client.post("/input/t1/login", json={"password": PW}).status_code == 200


def test_client_ip_without_proxies(app_module):
    from starlette.requests import Request
    req = Request({"type": "http", "headers": [(b"x-forwarded-for", b"1.2.3.4")], "client": ("10.0.0.5", 1234)})
    assert app_module.client_ip(req) == "10.0.0.5"  # TRUSTED_PROXIES=0 なら X-Forwarded-For を信じない


def test_cookie_secure_by_default(tmp_path, monkeypatch):
    m = load_app(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "COOKIE_SECURE", True)  # 既定（COOKIE_SECURE 未設定）と同じ
    c = TestClient(m.app)
    r = c.post("/admin/login", json={"password": ADMIN})
    assert "secure" in r.headers["set-cookie"].lower() and "httponly" in r.headers["set-cookie"].lower()
    monkeypatch.delenv("COOKIE_SECURE")
    import app as app_module
    importlib.reload(app_module)
    assert app_module.COOKIE_SECURE is True  # 環境変数がなければ Secure を付ける


def test_security_headers_and_framing(client):
    for path in ("/input/t1", "/admin", "/input", "/", "/manual", "/api/games/t1/state", "/static/board.css"):
        h = client.get(path).headers
        assert h["x-content-type-options"] == "nosniff" and h["strict-transport-security"] == "max-age=31536000", path
        assert h["referrer-policy"] == "same-origin", path
    for path in ("/input/t1", "/admin", "/input", "/", "/manual", "/nothing"):
        h = client.get(path).headers
        assert h["x-frame-options"] == "DENY" and h["content-security-policy"] == "frame-ancestors 'none'", path
    h = client.get("/t1").headers  # 閲覧画面だけは埋め込みを許す
    assert "x-frame-options" not in h and "content-security-policy" not in h
    for path in ("/input/", "/t1/", "/admin/"):  # 末尾の / の転送にも付ける
        r = client.get(path, follow_redirects=False)
        h = r.headers
        assert r.status_code == 308, path
        assert h["x-content-type-options"] == "nosniff" and h["strict-transport-security"] == "max-age=31536000", path
        assert h["x-frame-options"] == "DENY" and h["content-security-policy"] == "frame-ancestors 'none'", path


def test_head_is_answered_like_get(client):
    # 死活監視などが HEAD で確かめても 405 にならない。状態コード・ヘッダは GET と同じ
    for path in ("/", "/input", "/manual", "/t1", "/input/t1", "/api/games/t1/state", "/static/board.css"):
        g, h = client.get(path), client.head(path)
        assert h.status_code == g.status_code == 200, path
        assert h.headers["content-type"] == g.headers["content-type"], path
        assert h.headers["x-content-type-options"] == "nosniff", path
    assert client.head("/nothing").status_code == 404
    assert client.head("/input/t1/api/state").status_code == 200  # ログイン済み
    assert TestClient(client.app).head("/input/t1/api/state").status_code == 401  # 未ログインは GET と同じく 401
    r = client.head("/input/", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "../input"
    assert client.request("HEAD", "/admin/login").status_code == 405  # POST だけのルートは今までどおり


def test_requirements_txt_matches_lock():
    # Docker は requirements.txt（uv.lock から書き出したもの）で入れるので、版がずれていないかを確かめる
    import re
    import tomllib
    from pathlib import Path

    root = Path(__file__).parent.parent
    lock = {p["name"]: p["version"] for p in tomllib.loads((root / "uv.lock").read_text())["package"]}
    req = dict(re.findall(r"^([a-z0-9_.-]+)==([^\s;\\]+)", (root / "requirements.txt").read_text(), re.M))
    assert req and all(lock.get(name) == ver for name, ver in req.items()), \
        "requirements.txt が uv.lock と合いません。uv export --no-dev --no-emit-project --frozen -o requirements.txt で作り直してください"
    assert {"fastapi", "starlette", "uvicorn", "opentelemetry-api"} <= req.keys()


def test_removed_theme_is_gone(client):
    for path in ("/t1", "/input/t1", "/admin", "/manual"):
        text = client.get(path).text
        assert "jleague" not in text and "J.League" not in text, path
    css = client.get("/static/board.css").text
    assert "jleague" not in css and "--jl-" not in css and "JL Inter" not in css
    assert client.get("/static/vendor/inter/inter-latin-wght-normal.woff2").status_code == 404


def test_win_banner_uses_winning_team_color(client):
    css = client.get("/static/board.css").text
    assert '.banner[data-w="0"] { background: var(--team0)' in css and '.banner[data-w="1"] { background: var(--team1)' in css
    assert "banner.dataset.w = res.winner" in client.get("/static/board.js").text


def test_viewer_has_portrait_and_landscape_screen_options(client):
    html = client.get("/t1").text
    assert '<option value="portrait">縦長（9:16）</option>' in html and 'id="screen"' in html
    assert '<option value="landscape">横長（16:9）</option>' in html
    assert 'aql-scoreboard-screen-viewer' in html  # 読み込み前に端末の設定を当てる
    assert 'id="screen"' not in client.get("/input/t1").text  # 閲覧画面だけ
    css = client.get("/static/board.css").text
    assert ':root[data-screen="portrait"] .teams' in css and ':root[data-screen="landscape"] .teams' in css
    assert "bindScreen" in client.get("/static/board.js").text


def test_emblems_action_reset_undo_export(client):
    url = "https://example.com/crest.svg"
    r = post(client, type="emblems", emblems=[url, ""])
    assert r.status_code == 200 and r.json()["teams"][0]["emblem"] == url
    assert client.get("/api/games/t1/state").json()["teams"][0]["emblem"] == url  # 閲覧画面にも出す
    r = post(client, type="emblems", emblems=["javascript:alert(1)", ""])
    assert r.status_code == 409 and "https" in r.json()["detail"]
    post(client, type="correct", team=0, seat=0)
    post(client, type="reset")  # リセットしても残る
    assert client.get("/api/games/t1/state").json()["teams"][0]["emblem"] == url
    assert client.get("/input/t1/api/export").json()["teams"][0]["emblem"] == url
    post(client, type="emblems", emblems=["", "https://example.com/b.png"])
    post(client, type="undo")  # 取り消しで戻る
    assert [t["emblem"] for t in client.get("/api/games/t1/state").json()["teams"]] == [url, ""]


def test_emblem_input_fields_present(client):
    html = client.get("/input/t1").text
    assert 'id="e0"' in html and 'id="e1"' in html and 'id="emblems"' in html


# ===== 閲覧用ID（部屋の共通URL） =====
def make_view(c, vid):
    return c.post("/admin/api/views", json={"id": vid})


def test_view_id_create_rules(client):
    r = make_view(client, " Room304 ")
    assert r.status_code == 200 and r.json()["id"] == "room304"  # 小文字にそろえる
    v = r.json()["views"][0]
    assert (v["id"], v["game_id"], v["title"], v["updated_at"], v["history"]) == ("room304", None, "", None, [])
    assert make_view(client, "room304").status_code == 409  # 重複
    assert make_view(client, "t1").status_code == 409  # 試合IDと同じ
    assert make_view(client, "admin").status_code == 409  # 予約語
    assert make_view(client, "bad id").status_code == 409
    # 逆向き：閲覧用IDと同じ試合IDは作れない（管理者・出題者とも）
    assert create(client, "room304", "pass-x").status_code == 409


def test_view_id_assign_switches_viewer(client):
    create(client, "t2", "pass-t2")
    client.post("/input/t2/login", json={"password": "pass-t2"})
    make_view(client, "Room304")
    # 未割り当て：閲覧画面は開けて、状態は「準備中」
    assert client.get("/Room304").status_code == 200
    assert client.get("/api/games/room304/state").json() == {"waiting": True, "view_id": "room304", "version": "waiting"}
    # t1 に割り当てると t1 の得点が見える
    post(client, gid="t1", type="rename", names=["東海", "向陽"], title="第1試合")
    assert post(client, gid="t1", type="view", view_id="ROOM304").status_code == 200
    s1 = client.get("/api/games/room304/state").json()
    assert s1["game_id"] == "t1" and s1["title"] == "第1試合" and s1["view_id"] == "room304"
    assert s1["version"].startswith("t1/")
    assert "log" not in s1 and "question" not in s1  # 閲覧用の応答（表示OFFの項目は含まない）
    # t2 が後から割り当てると t2 に切り替わる（後勝ち）。版番号も変わる
    assert post(client, gid="t2", type="view", view_id="room304").status_code == 200
    s2 = client.get("/api/games/room304/state").json()
    assert s2["game_id"] == "t2" and s2["version"] != s1["version"]
    # 入力画面の一覧
    assert client.get("/input/t1/api/views").json()["views"][0]["game_id"] == "t2"
    # 試合の個別URLは今までどおり
    assert client.get("/api/games/t1/state").json()["game_id"] == "t1"
    # 無い閲覧用IDには割り当てられない（入力画面からは作れない）
    assert post(client, gid="t1", type="view", view_id="room999").status_code == 409
    assert client.get("/api/games/room999/state").status_code == 404


def test_view_id_requires_login_and_admin(app_module, client):
    make_view(client, "room304")
    other = TestClient(app_module.app)
    assert other.post("/input/t1/api/action", json={"type": "view", "view_id": "room304"}).status_code == 401
    assert other.get("/input/t1/api/views").status_code == 401
    assert other.get("/admin/api/views").status_code == 401
    assert make_view(other, "room305").status_code == 401
    assert other.delete("/admin/api/views/room304").status_code == 401
    # 閲覧は認証なし
    assert other.get("/api/games/room304/state").status_code == 200


def test_view_id_delete_and_game_delete(client):
    make_view(client, "room304")
    post(client, type="view", view_id="room304")
    # 試合を消すと閲覧用IDは残り、未割り当て（準備中）に戻る
    assert client.delete("/admin/api/games/t1").status_code == 200
    assert client.get("/api/games/room304/state").json()["waiting"] is True
    assert client.get("/admin/api/views").json()["views"][0]["game_id"] is None
    # 閲覧用IDを消すと見つからない
    assert client.delete("/admin/api/views/Room304").status_code == 200
    assert client.get("/api/games/room304/state").status_code == 404
    assert client.get("/room304").status_code == 404
    assert client.delete("/admin/api/views/room304").status_code == 404


def test_view_id_ui_present(client):
    assert 'id="fold-view"' in client.get("/input/t1").text
    assert 'id="viewform"' in client.get("/admin").text
    assert 'class="waiting"' in client.get("/t1").text


def test_view_id_only_admin_made_games_can_assign(app_module, client):
    """合言葉（出題者の入口）で作った試合からは閲覧用IDを割り当てられない。管理者は割り当てられる。"""
    make_view(client, "room304")
    client.put("/admin/api/create-code", json={"code": "aql-2026"})
    u = TestClient(app_module.app)
    assert user_create(u, "aql-2026", gid="u1").status_code == 200  # 作成と同時に u1 にログイン済み
    assert u.get("/input/u1/api/views").json()["can_assign"] is False
    r = u.post("/input/u1/api/action", json={"type": "view", "view_id": "room304"})
    assert r.status_code == 409 and "使えません" in r.json()["detail"]
    assert client.get("/api/games/room304/state").json()["waiting"] is True
    # 管理者が作った試合は割り当てられる
    assert client.get("/input/t1/api/views").json()["can_assign"] is True
    assert post(client, type="view", view_id="room304").status_code == 200
    # 管理者は、出題者が作った試合にも向けられる・未割り当てにも戻せる
    r = client.put("/admin/api/views/room304", json={"game_id": "U1"})
    assert r.status_code == 200 and r.json()["views"][0]["game_id"] == "u1"
    assert client.put("/admin/api/views/room304", json={"game_id": "nothing"}).status_code == 409
    assert client.put("/admin/api/views/room999", json={"game_id": "t1"}).status_code == 409
    assert client.put("/admin/api/views/room304", json={"game_id": None}).json()["views"][0]["game_id"] is None
    assert u.put("/admin/api/views/room304", json={"game_id": "u1"}).status_code == 401


def test_view_id_history(client):
    make_view(client, "room304")
    create(client, "t2", "pass-t2")
    client.post("/input/t2/login", json={"password": "pass-t2"})
    post(client, type="view", view_id="room304")
    post(client, gid="t2", type="view", view_id="room304")
    client.put("/admin/api/views/room304", json={"game_id": "t1"})
    client.delete("/admin/api/games/t1")
    h = client.get("/admin/api/views").json()["views"][0]["history"]  # 新しい順
    assert [(x["prev"], x["game_id"], x["by"]) for x in h] == [
        ("t1", None, "delete"), ("t2", "t1", "admin"), ("t1", "t2", "input"), (None, "t1", "input")]
    assert all(x["at"] for x in h) and h[1]["ip"]
    # 入力画面の一覧には履歴を出さない
    assert "history" not in client.get("/input/t2/api/views").json()["views"][0]
    # 閲覧用IDを消すと履歴も消える
    client.delete("/admin/api/views/room304")
    make_view(client, "room304")
    assert client.get("/admin/api/views").json()["views"][0]["history"] == []


def test_view_id_history_is_bounded(app_module, client):
    make_view(client, "room304")
    with app_module._lock:
        for _ in range(app_module.ALIAS_LOG_KEEP + 20):
            app_module.assign_alias("room304", "t1", "admin")
    with app_module._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM alias_log").fetchone()[0] == app_module.ALIAS_LOG_KEEP


def test_action_waiting_for_lock_after_game_deleted(app_module, client):
    """入力の操作がロック待ちの間に試合が削除されたら、何もせず 404（消えた試合に閲覧用IDを向け直さない）。"""
    import threading
    make_view(client, "room304")
    res = {}
    app_module._lock.acquire()
    try:
        t = threading.Thread(target=lambda: res.update(r=post(client, type="view", view_id="room304")))
        t.start()
        t.join(0.5)  # ログインの確認を通ってロック待ちになる
        assert app_module.delete_game("t1")
    finally:
        app_module._lock.release()
    t.join(5)
    assert res["r"].status_code == 404
    assert client.get("/admin/api/views").json()["views"][0]["game_id"] is None
    with app_module._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM states WHERE game_id = 't1'").fetchone()[0] == 0
    # 同じIDで試合を作り直しても、閲覧用IDは確認なしにその試合を出さない
    assert create(client, "t1", "pass-new").status_code == 200
    assert client.get("/api/games/room304/state").json()["waiting"] is True


def test_create_game_clears_stale_alias(app_module, client):
    make_view(client, "room304")
    with app_module._conn() as conn:  # 古い版の DB などで、無い試合を指したまま残った割り当て
        conn.execute("UPDATE aliases SET game_id = 'ghost'")
    assert client.get("/api/games/room304/state").json()["waiting"] is True
    assert create(client, "ghost", "pass-ghost").status_code == 200
    assert client.get("/api/games/room304/state").json()["waiting"] is True


def test_input_view_select_has_no_default(client):
    html = client.get("/input/t1").text
    assert "選んでください" in html and 'id="view_deny"' in html and "confirm(" in html


# ===== 閲覧用 API の応答の使い回し =====
def test_view_cache_reuses_and_write_invalidates(app_module, client):
    calls = []
    orig = app_module.snapshot
    app_module.snapshot = lambda gid, full: (calls.append(gid), orig(gid, full))[1]
    try:
        v1 = client.get("/api/games/t1/state").json()
        v2 = client.get("/api/games/t1/state").json()
        assert v1 == v2 and len(calls) == 1  # 2回目は使い回し
        # 書き込みがあれば、次の取得は作り直す（操作はすぐ届く）
        post(client, type="correct", team=0, seat=0)
        v3 = client.get("/api/games/t1/state").json()
        assert v3["version"] != v1["version"] and v3["teams"][0]["seats"][0]["score"] == 2
        # 閲覧用IDも同じ
        make_view(client, "room304")
        assert client.get("/api/games/room304/state").json()["waiting"] is True
        post(client, type="view", view_id="room304")
        assert client.get("/api/games/room304/state").json()["game_id"] == "t1"
    finally:
        app_module.snapshot = orig


def test_view_cache_expires_and_can_be_disabled(app_module, client, monkeypatch):
    client.get("/api/games/t1/state")
    with app_module._conn() as conn:  # API を通らない書き換え（世代は上がらない）
        conn.execute("UPDATE states SET body = json_set(body, '$.title', '直接') WHERE game_id = 't1'")
    assert client.get("/api/games/t1/state").json()["title"] == ""  # TTL の間は使い回す
    monkeypatch.setattr(app_module, "VIEW_CACHE_TTL", 0)
    assert client.get("/api/games/t1/state").json()["title"] == "直接"


def test_view_cache_not_stored_if_written_meanwhile(app_module, client):
    gen = app_module.view_cache_gen()
    app_module.view_cache_bump()  # 応答を作っている間に書き込みがあった
    app_module.view_cache_put("t1", gen, b'{"stale":true}')
    assert app_module.view_cache_get("t1") is None
    assert "stale" not in client.get("/api/games/t1/state").json()


def test_view_cache_404_and_headers(client):
    assert client.get("/api/games/nothing/state").status_code == 404
    r = client.get("/api/games/t1/state")
    assert r.headers["content-type"].startswith("application/json") and "no-cache" in r.headers["cache-control"]
    assert client.head("/api/games/t1/state").status_code == 200


def test_viewer_guide_can_be_dismissed(client):
    js = client.get("/static/board.js").text
    assert "guideDismissed" in js and "押すと閉じます" in js and "次の部屋の案内を表示" in js  # 閉じた後に出し直すボタン


# ===== 参加者名の候補（マスタ） =====
def test_members_import_skips_header_duplicates_and_bad_rows(client):
    csv = "﻿チーム名,参加者名\r\nチーム甲,鈴木\r\nチーム甲,鈴木\r\nチーム甲,佐藤\r\nチーム乙,高橋\r\n,誰か\r\nチーム甲,\r\nチーム甲,とても長すぎる名\r\nチーム甲,伊藤,余分\r\n\r\n"
    r = client.post("/admin/api/members", json={"csv": csv})
    assert r.status_code == 200
    d = r.json()
    assert d["imported"] == 3 and d["skipped"] == 4 and d["total"] == 3
    assert {t["team"]: t["count"] for t in d["teams"]} == {"チーム甲": 2, "チーム乙": 1}
    # 見出しなしでも読める。取り込みは全件の置き換え
    d = client.post("/admin/api/members", json={"csv": "チーム丙,山田\n"}).json()
    assert d["total"] == 1 and d["teams"] == [{"team": "チーム丙", "count": 1}]


def test_members_csv_roundtrip(client):
    client.post("/admin/api/members", json={"csv": "チーム甲,鈴木\nチーム甲,\"渡辺,中村\"\nチーム乙,高橋\n"})
    r = client.get("/admin/api/members.csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    text = r.content.decode("utf-8")
    assert text.startswith("﻿チーム名,参加者名\r\n")
    assert client.post("/admin/api/members", json={"csv": text}).json()["imported"] == 3


def test_members_candidates_exact_team_match(client):
    client.post("/admin/api/members", json={"csv": "チーム甲,鈴木\nチーム甲,佐藤\nチーム甲2,別人\n"})
    assert client.get("/input/t1/api/members").json() == {"teams": [[], []]}
    post(client, type="rename", names=["チーム甲", "チーム"])
    assert client.get("/input/t1/api/members").json() == {"teams": [["佐藤", "鈴木"], []]}


def test_roster_save_adds_new_names_to_master(client):
    client.post("/admin/api/members", json={"csv": "チーム甲,鈴木\n"})
    post(client, type="rename", names=["チーム甲", "チーム乙"])
    players = [["鈴木", "新人"], ["", ""], ["新人", ""], ["", ""], ["", ""]]
    assert post(client, type="roster", team=0, players=players).status_code == 200
    post(client, type="roster", team=1, players=[["高橋", ""]] + [["", ""]] * 4)
    assert client.get("/input/t1/api/members").json() == {"teams": [["新人", "鈴木"], ["高橋"]]}
    # 保存に失敗したときは加えない
    assert post(client, type="roster", team=0, players=[["とても長すぎる名", ""]] + [["", ""]] * 4).status_code == 409
    assert client.get("/admin/api/members").json()["total"] == 3


def test_members_limit(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "MEMBERS_MAX", 2)
    assert client.post("/admin/api/members", json={"csv": "A,a\nA,b\nA,c\n"}).status_code == 409
    client.post("/admin/api/members", json={"csv": "A,a\n"})
    post(client, type="rename", names=["A", "B"])
    post(client, type="roster", team=0, players=[["b", "c"]] + [["", ""]] * 4)
    assert client.get("/admin/api/members").json()["total"] == 2
    assert client.post("/admin/api/members", json={"csv": "A," + "x" * 300000}).status_code == 413


def test_members_auth(app_module):
    c = TestClient(app_module.app)
    assert c.get("/admin/api/members").status_code == 401
    assert c.get("/admin/api/members.csv").status_code == 401
    assert c.post("/admin/api/members", json={"csv": "A,a"}).status_code == 401
    admin_login(c)
    create(c, "t2", "pass-t2")
    c2 = TestClient(app_module.app)
    assert c2.get("/input/t2/api/members").status_code == 401


# ===== 1.0.0 のセキュリティ修正 =====
def code_game(client, app_module, gid="u1"):
    """作成用の合言葉で試合を作り、その試合だけにログインした（管理者ではない）クライアントを返す。"""
    assert client.put("/admin/api/create-code", json={"code": "code-1234"}).status_code == 200
    c = TestClient(app_module.app, raise_server_exceptions=False)
    assert c.post("/input", json={"id": gid, "password": "pass-u1", "code": "code-1234"}).status_code == 200
    return c


def test_members_hidden_from_games_made_with_code(client, app_module):
    client.post("/admin/api/members", json={"csv": "チーム甲,鈴木\n"})
    c = code_game(client, app_module)
    assert post(c, "u1", type="rename", names=["チーム甲", "チーム乙"]).status_code == 200
    assert c.get("/input/u1/api/members").json() == {"teams": [[], []]}
    # 名前は手で入れて保存できるが、候補（マスタ）には加えない
    assert post(c, "u1", type="roster", team=0, players=[["新人", ""]] + [["", ""]] * 4).status_code == 200
    assert client.get("/admin/api/members").json()["total"] == 1


def test_malformed_emblem_url_is_409(client, app_module):
    c = TestClient(app_module.app, raise_server_exceptions=False, cookies=client.cookies)
    for url in ("https://[", "https://[::1", "https://[x]/a.png"):
        r = post(c, type="emblems", emblems=[url, ""])
        assert r.status_code == 409 and "https://" in r.json()["detail"], url


def test_history_is_capped_and_noop_is_not_saved(client, app_module, monkeypatch):
    def rows(gid):
        with app_module._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM states WHERE game_id = ?", (gid,)).fetchone()[0]
    create(client, "t2", "pass-t2")
    v = post(client, type="rename", names=["甲", "乙"]).json()["version"]
    n = rows(GAME)
    assert post(client, type="rename", names=["甲", "乙"]).json()["version"] == v
    assert rows(GAME) == n
    monkeypatch.setattr(app_module, "HISTORY_KEEP", 5)
    for i in range(12):
        assert post(client, type="rename", names=[f"甲{i}", "乙"]).status_code == 200
    assert rows(GAME) == 5 and rows("t2") == 1  # ほかの試合の履歴は消さない
    assert client.get("/api/games/t1/state").json()["teams"][0]["name"] == "甲11"
    for i in (10, 9, 8, 7):
        assert post(client, type="undo").json()["teams"][0]["name"] == f"甲{i}"
    assert post(client, type="undo").status_code == 409


def test_oversized_input_is_422_with_message(client):
    for body in ({"names": ["a"] * 100}, {"title": "a" * 100000}, {"players": [["a"] * 100] * 5, "team": 0},
                 {"emblems": ["https://x.example/" + "a" * 100000, ""]}, {"targets": [2] * 100}):
        r = post(client, type="rename", **body)
        assert r.status_code == 422 and isinstance(r.json()["detail"], str), body.keys()
        assert "a" * 100 not in r.text  # 入力をそのまま返さない
    # 上限までは、これまでどおり切り詰めるか、理由を返す
    assert len(post(client, type="rename", names=["a" * 100, "b"]).json()["teams"][0]["name"]) == 30
    assert post(client, type="emblems", emblems=["https://x.example/" + "a" * 2100, ""]).status_code == 409


def test_cookie_path_and_old_root_cookie_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("COOKIE_PATH", "/score")
    m = load_app(tmp_path, monkeypatch)
    c = TestClient(m.app)
    for r in (c.post("/admin/login", json={"password": ADMIN}), c.post("/admin/logout")):
        cookies = [h.lower() for h in r.headers.get_list("set-cookie")]
        assert len(cookies) == 2
        assert any("path=/score" in h for h in cookies)
        assert any(h.split("path=")[1].split(";")[0] == "/" and "max-age=0" in h for h in cookies)


def test_cookie_path_default_sets_only_one_cookie(client):
    r = client.post("/admin/login", json={"password": ADMIN})
    assert len(r.headers.get_list("set-cookie")) == 1 and "path=/;" in r.headers["set-cookie"].lower() + ";"


def test_wal_and_read_does_not_write(client, app_module):
    with app_module._conn() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        conn.execute("DELETE FROM states WHERE game_id = 't1'")
    app_module.view_cache_bump()
    assert client.get("/api/games/t1/state").status_code == 404
    assert client.get("/admin/api/games").json()["games"] == []
    with app_module._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM states").fetchone()[0] == 0


def test_first_access_is_initialized_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    m = load_app(tmp_path, monkeypatch)
    with ThreadPoolExecutor(8) as ex:
        keys = set(ex.map(lambda _: m.secret_key(), range(16)))
    assert len(keys) == 1
