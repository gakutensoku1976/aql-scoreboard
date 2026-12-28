"""AQL スコアボード: 試合ごとに、入力画面で正誤を記録し、閲覧画面で得点状況を表示する。

URL（本番では先頭に /score が付く）
  /             試合IDを入れて閲覧画面へ
  /<ID>         閲覧画面（認証なし）。ID は試合ID、または閲覧用ID（部屋の共通URL。割り当てた試合を出す）
  /input        出題者の入口（既存の試合の入力画面へ移る／作成用の合言葉で新しい試合を作る）
  /input/<ID>   入力画面（試合ごとのパスワードでログイン）
  /manual       マニュアル（出題者の入口・入力画面からリンク）
  /admin        管理者画面（試合の作成・一覧・削除、閲覧用ID、参加者名の候補の CSV。ADMIN_PASSWORD でログイン）

環境変数
  ADMIN_PASSWORD 管理者パスワード（未設定なら管理者画面は使えない）
  SECRET_KEY     ログイン状態の署名鍵（未設定なら初回に作って DB に保存）
  COOKIE_SECURE  ログインの Cookie に Secure を付けるか（既定 "1"。手元で http://localhost を使うときは "0"）
  COOKIE_PATH    ログインの Cookie を送る範囲（既定 "/"。/score の下で動く本番では "/score"。同居の別アプリに送らない）
  TRUSTED_PROXIES 前に立つプロキシの段数（既定 0）。本番は CloudFront と nginx の 2。接続元の IP を
                 X-Forwarded-For の後ろからこの段数だけ戻って取る（前の方は利用者が偽れるので使わない）
  DB_PATH        SQLite ファイル（既定 "data/scoreboard.db"）
  MAX_QUESTIONS  規定問題数（既定 40）
  VIEW_CACHE_TTL 閲覧用 API の応答を使い回す秒数（既定 1.0。0 で使い回さない）。書き込みがあればすぐ捨てる
"""

import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import csv
import io
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import game

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") != "0"
COOKIE_PATH = os.environ.get("COOKIE_PATH", "/") or "/"
TRUSTED_PROXIES = int(os.environ.get("TRUSTED_PROXIES", "0"))
DB_PATH = os.environ.get("DB_PATH", "data/scoreboard.db")
MAX_QUESTIONS = int(os.environ.get("MAX_QUESTIONS", "40"))
STATIC = Path(__file__).parent / "static"
VIEW_CACHE_TTL = float(os.environ.get("VIEW_CACHE_TTL", "1.0"))

_lock = threading.Lock()
# 記録の時刻は日本時間（コンテナの TZ 設定や tzdata に頼らない）
JST = timezone(timedelta(hours=9), "JST")


def now_jst():
    return datetime.now(JST).replace(microsecond=0)


# ===== DB =====
# games: 試合ID・入力用パスワードのハッシュ。states: 試合ごとの状態の履歴（undo は最新行の削除）。
# settings: 試合ごとの閲覧画面の表示設定（履歴とは別に持ち、取り消し・リセットの対象にしない）。meta: 署名鍵
_ready = False
_init_lock = threading.Lock()


def _conn():
    if not _ready:
        with _init_lock:  # 最初の同時アクセスで、表の作成と移行が二重に走らないように
            if not _ready:
                _init_db()
    return sqlite3.connect(DB_PATH)


def _init_db():
    """表を作り、古い形の DB を移行する（起動後の最初の接続で1回だけ。_init_lock の中で呼ぶ）。"""
    global _ready
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
        # 読み出しと書き込みが互いを待たせないようにする（設定は DB ファイルに残る）
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(states)")]
            if cols and "game_id" not in cols:
                # 1試合版の DB（QLA2026 まで）は消さずに名前を変えて残す
                conn.execute("ALTER TABLE states RENAME TO legacy_states")
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'settings'").fetchone():
                    conn.execute("ALTER TABLE settings RENAME TO legacy_settings")
            conn.execute("CREATE TABLE IF NOT EXISTS games (id TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS states (id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT NOT NULL, body TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS states_game ON states (game_id, id)")
            conn.execute("CREATE TABLE IF NOT EXISTS settings (game_id TEXT PRIMARY KEY, rev INTEGER NOT NULL, body TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            # 閲覧用ID（部屋の共通URL）。管理者が作り、出題者が入力画面から自分の試合を割り当てる（後勝ち）。
            # game_id が NULL なら未割り当て
            conn.execute("CREATE TABLE IF NOT EXISTS aliases (id TEXT PRIMARY KEY, game_id TEXT,"
                         " created_at TEXT NOT NULL, updated_at TEXT)")
            # 割り当ての履歴（誰がいつどの試合に向けたか。乗っ取り・誤操作を後から追うため）。閲覧用IDごとに新しい方から残す
            conn.execute("CREATE TABLE IF NOT EXISTS alias_log (id INTEGER PRIMARY KEY AUTOINCREMENT, alias TEXT NOT NULL,"
                         " prev_game TEXT, game_id TEXT, by TEXT NOT NULL, ip TEXT, at TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS alias_log_alias ON alias_log (alias, id)")
            # 参加者名の候補（マスタ）。チーム名は試合のチーム名と完全一致で引く
            conn.execute("CREATE TABLE IF NOT EXISTS members (team TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (team, name))")
            # 誰が作った試合か（admin=管理者画面、input=出題者の入口で合言葉を使って作成）
            if "created_by" not in [r[1] for r in conn.execute("PRAGMA table_info(games)")]:
                conn.execute("ALTER TABLE games ADD COLUMN created_by TEXT NOT NULL DEFAULT 'admin'")
            # 最後に得点を入力（○・×・スルー）した時刻。リセット・取り消しでは戻さない（削除の判断に使う）
            if "last_input_at" not in [r[1] for r in conn.execute("PRAGMA table_info(games)")]:
                conn.execute("ALTER TABLE games ADD COLUMN last_input_at TEXT")
                # 既存の試合は、今の判定の記録に残る最後の時刻から始める
                for (gid,) in conn.execute("SELECT id FROM games").fetchall():
                    row = conn.execute("SELECT body FROM states WHERE game_id = ? ORDER BY id DESC LIMIT 1", (gid,)).fetchone()
                    ats = [e["at"] for e in json.loads(row[0]).get("log", []) if e.get("at")] if row else []
                    if ats:
                        conn.execute("UPDATE games SET last_input_at = ? WHERE id = ?", (max(ats), gid))
            # 状態の行が無い試合（古い版の DB などで残ったもの）には、最初の状態を入れておく（load は読むだけなので）
            for (gid,) in conn.execute("SELECT id FROM games WHERE id NOT IN (SELECT game_id FROM states)").fetchall():
                conn.execute("INSERT INTO states (game_id, body) VALUES (?, ?)",
                             (gid, json.dumps(game.new_state(max_questions=MAX_QUESTIONS), ensure_ascii=False)))
        _ready = True


DEFAULT_DISPLAY = {"show_question": False, "show_log": False}  # 既定はどちらも表示しない


def load_display(gid):
    with _conn() as conn:
        row = conn.execute("SELECT rev, body FROM settings WHERE game_id = ?", (gid,)).fetchone()
    if row is None:
        return {**DEFAULT_DISPLAY, "guide": game.new_guide()}, 0
    body = json.loads(row[1])
    # 次の部屋の案内（guide）も同じ行に持つ。古い行には無いので既定値で補う
    return {**DEFAULT_DISPLAY, **body, "guide": {**game.new_guide(), **body.get("guide", {})}}, row[0]


def save_display(gid, display):
    with _conn() as conn:
        conn.execute(
            "INSERT INTO settings (game_id, rev, body) VALUES (?, 1, ?)"
            " ON CONFLICT(game_id) DO UPDATE SET rev = rev + 1, body = excluded.body",
            (gid, json.dumps(display)),
        )


def load(gid):
    """その試合の現在の状態と版番号。状態は states テーブルの最新行（試合の作成時に必ず1行入る）。読むだけで書き込まない。"""
    with _conn() as conn:
        row = conn.execute("SELECT id, body FROM states WHERE game_id = ? ORDER BY id DESC LIMIT 1", (gid,)).fetchone()
    if row is None:  # 読む直前に試合が削除された
        raise HTTPException(status_code=404, detail="試合が見つかりません")
    return json.loads(row[1]), row[0]


HISTORY_KEEP = 300  # 試合ごとに残す履歴の行数（＝取り消せる回数の上限）。操作の繰り返しでディスクを埋めさせない


def push(gid, state):
    """状態を1行足す。今の状態と同じなら何もしない。古い行は HISTORY_KEEP を越えた分だけ消す。"""
    body = json.dumps(state, ensure_ascii=False)
    with _conn() as conn:
        row = conn.execute("SELECT body FROM states WHERE game_id = ? ORDER BY id DESC LIMIT 1", (gid,)).fetchone()
        if row and row[0] == body:
            return
        conn.execute("INSERT INTO states (game_id, body) VALUES (?, ?)", (gid, body))
        conn.execute("DELETE FROM states WHERE game_id = ? AND id <= (SELECT id FROM states WHERE game_id = ?"
                     " ORDER BY id DESC LIMIT 1 OFFSET ?)", (gid, gid, HISTORY_KEEP))


def pop(gid):
    with _conn() as conn:
        n = conn.execute("SELECT COUNT(*) FROM states WHERE game_id = ?", (gid,)).fetchone()[0]
        if n <= 1:
            raise game.RuleError("これ以上取り消せません")
        conn.execute("DELETE FROM states WHERE id = (SELECT MAX(id) FROM states WHERE game_id = ?)", (gid,))


def reset(gid, state):
    """チーム名・エンブレム・参加者名・空席・試合名・勝利点の設定を残して最初の状態に戻す。"""
    names = [t["name"] for t in state["teams"]]
    rosters = [game.roster(t) for t in state["teams"]]
    vacants = [game.vacancies(t) for t in state["teams"]]
    with _conn() as conn:
        conn.execute("DELETE FROM states WHERE game_id = ?", (gid,))
        body = game.new_state(names=names, max_questions=MAX_QUESTIONS, rosters=rosters,
                              title=state.get("title", ""),
                              custom_target=bool(state.get("custom_target")),
                              targets=state.get("targets", [game.WIN_SCORE, game.WIN_SCORE]),
                              no_question_limit=bool(state.get("no_question_limit")), vacants=vacants,
                              emblems=game.emblems_of(state))
        conn.execute("INSERT INTO states (game_id, body) VALUES (?, ?)", (gid, json.dumps(body, ensure_ascii=False)))


def snapshot(gid, full):
    """full=True は入力画面用（すべて含む）。False は閲覧画面用で、OFF の項目を応答から外す。"""
    state, sid = load(gid)
    display, rev = load_display(gid)
    v = {**game.view(state), "game_id": gid, "display": display, "version": f"{sid}.{rev}"}
    if full:
        return v
    if not display["show_question"]:
        del v["question"], v["max_questions"]
        v["log"] = [{k: x for k, x in e.items() if k != "q"} for e in v["log"]]
    if not display["show_log"]:
        del v["log"]
    # 次の部屋の案内は、表示中のときだけ閲覧用の応答に入れる
    if not display["guide"]["show"]:
        v["display"] = {**display, "guide": {"show": False}}
    return v


# ===== 試合（作成・一覧・削除） =====
ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
RESERVED = {"admin", "input", "static", "api", "manual"}
PW_MIN, PW_MAX = 4, 64


def norm_id(gid):
    return (gid or "").strip().lower()


def pw_hash_of(gid):
    with _conn() as conn:
        row = conn.execute("SELECT pw_hash FROM games WHERE id = ?", (gid,)).fetchone()
    return row[0] if row else None


# scrypt は1回に約16MB のメモリと数十 ms の CPU を使う。ログインしていない人の試行でも動くので、
# 同時に動かす数を絞り（メモリの小さいサーバーを使い果たさせない）、空かなければ「混雑中」で断る
SCRYPT_SLOTS, SCRYPT_WAIT = 3, 2.0
_scrypt_slots = threading.BoundedSemaphore(SCRYPT_SLOTS)


def _scrypt(pw, salt):
    if not _scrypt_slots.acquire(timeout=SCRYPT_WAIT):
        raise HTTPException(status_code=503, detail="混み合っています。少し待ってからもう一度試してください")
    try:
        return hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    finally:
        _scrypt_slots.release()


def hash_password(pw):
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_scrypt(pw, salt).hex()}"


def verify_password(pw, stored):
    if len(pw or "") > PW_MAX:  # 登録できない長さは照合せずに不一致（長い入力で scrypt を重くさせない）
        return False
    _, salt, h = stored.split("$")
    return hmac.compare_digest(_scrypt(pw, bytes.fromhex(salt)).hex(), h)


def create_game(gid, pw, title="", created_by="admin"):
    gid = norm_id(gid)
    if not ID_RE.match(gid):
        raise game.RuleError("試合IDは半角英数字と - _ で1〜32文字にしてください")
    if gid in RESERVED:
        raise game.RuleError(f"「{gid}」は試合IDに使えません")
    if not PW_MIN <= len(pw or "") <= PW_MAX:
        raise game.RuleError(f"パスワードは{PW_MIN}〜{PW_MAX}文字にしてください")
    body = game.new_state(max_questions=MAX_QUESTIONS, title=(title or "").strip()[:game.TITLE_MAX])
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM games WHERE id = ?", (gid,)).fetchone():
            raise game.RuleError(f"試合ID「{gid}」はすでにあります")
        if conn.execute("SELECT 1 FROM aliases WHERE id = ?", (gid,)).fetchone():
            raise game.RuleError(f"「{gid}」は閲覧用IDとして使われています")
        conn.execute("DELETE FROM states WHERE game_id = ?", (gid,))
        conn.execute("DELETE FROM settings WHERE game_id = ?", (gid,))
        # 同じIDの古い試合を指したままの閲覧用IDがあれば外す（新しい試合を確認なしに出さない）
        conn.execute("UPDATE aliases SET game_id = NULL WHERE game_id = ?", (gid,))
        if created_by != "admin" and conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] >= MAX_GAMES:
            raise game.RuleError(f"試合の数が上限（{MAX_GAMES}件）に達しています。運営に連絡してください")
        conn.execute("INSERT INTO games (id, pw_hash, created_at, created_by) VALUES (?, ?, ?, ?)",
                     (gid, hash_password(pw), now_jst().isoformat(), created_by))
        conn.execute("INSERT INTO states (game_id, body) VALUES (?, ?)", (gid, json.dumps(body, ensure_ascii=False)))
    return gid


def delete_game(gid):
    with _conn() as conn:
        n = conn.execute("DELETE FROM games WHERE id = ?", (gid,)).rowcount
        conn.execute("DELETE FROM states WHERE game_id = ?", (gid,))
        conn.execute("DELETE FROM settings WHERE game_id = ?", (gid,))
        # その試合を表示していた閲覧用IDは残し、未割り当てに戻す（履歴には「試合の削除」として残す）
        now = now_jst().isoformat()
        for (aid,) in conn.execute("SELECT id FROM aliases WHERE game_id = ?", (gid,)).fetchall():
            conn.execute("INSERT INTO alias_log (alias, prev_game, game_id, by, ip, at) VALUES (?, ?, NULL, 'delete', NULL, ?)",
                         (aid, gid, now))
        conn.execute("UPDATE aliases SET game_id = NULL, updated_at = ? WHERE game_id = ?", (now, gid))
    with _fail_lock:
        for k in [k for k in _failures if k.startswith(f"in:{gid}|")]:
            _failures.pop(k, None)
        _targets.pop(f"in:{gid}", None)
    return n > 0


def list_games():
    with _conn() as conn:
        rows = conn.execute("SELECT id, created_at, created_by, last_input_at FROM games ORDER BY created_at, id").fetchall()
    out = []
    for gid, created, created_by, last_input in rows:
        try:
            v = game.view(load(gid)[0])
        except HTTPException:  # 一覧を作っている間に削除された試合
            continue
        res = v["result"]
        out.append({
            "id": gid, "created_at": created, "created_by": created_by, "last_input_at": last_input, "title": v["title"],
            "teams": [{"name": t["name"], "score": t["score"]} for t in v["teams"]],
            "question": v["question"], "max_questions": v["max_questions"], "no_question_limit": v["no_question_limit"],
            "result": None if res is None else {**res, "winner_name": None if res["winner"] is None else v["teams"][res["winner"]]["name"]},
        })
    return out


# ===== 閲覧用ID（部屋の共通URL） =====
# /<閲覧用ID> は、割り当てられた試合の閲覧画面を出す。同じ部屋で順に行う試合を1つの URL で見せるため。
# 作成・削除は管理者だけ。割り当ては各試合の入力画面から（後勝ち）。試合IDとは名前を共有し、重ならない
def create_alias(aid):
    aid = norm_id(aid)
    if not ID_RE.match(aid):
        raise game.RuleError("閲覧用IDは半角英数字と - _ で1〜32文字にしてください")
    if aid in RESERVED:
        raise game.RuleError(f"「{aid}」は閲覧用IDに使えません")
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM games WHERE id = ?", (aid,)).fetchone():
            raise game.RuleError(f"「{aid}」は試合IDとして使われています")
        if conn.execute("SELECT 1 FROM aliases WHERE id = ?", (aid,)).fetchone():
            raise game.RuleError(f"閲覧用ID「{aid}」はすでにあります")
        conn.execute("INSERT INTO aliases (id, game_id, created_at) VALUES (?, NULL, ?)", (aid, now_jst().isoformat()))
    return aid


def delete_alias(aid):
    aid = norm_id(aid)
    with _conn() as conn:
        conn.execute("DELETE FROM alias_log WHERE alias = ?", (aid,))
        return conn.execute("DELETE FROM aliases WHERE id = ?", (aid,)).rowcount > 0


ALIAS_LOG_KEEP = 100  # 閲覧用IDごとに残す履歴の件数


def list_aliases(history=0, titles=True):
    """閲覧用IDの一覧。history>0 なら新しい方から history 件の割り当て履歴を付ける（管理者画面用）。"""
    with _conn() as conn:
        rows = conn.execute("SELECT a.id, g.id, a.created_at, a.updated_at"
                            " FROM aliases a LEFT JOIN games g ON g.id = a.game_id ORDER BY a.id").fetchall()
        logs = {aid: conn.execute("SELECT prev_game, game_id, by, ip, at FROM alias_log WHERE alias = ?"
                                  " ORDER BY id DESC LIMIT ?", (aid, history)).fetchall()
                for aid, *_ in rows} if history else {}
    out = []
    for aid, gid, created, updated in rows:
        v = {"id": aid, "game_id": gid, "created_at": created, "updated_at": updated}
        if titles:
            try:
                v["title"] = load(gid)[0].get("title", "") if gid else ""
            except HTTPException:  # 一覧を作っている間に削除された試合
                v["title"] = ""
        if history:
            v["history"] = [{"prev": p, "game_id": g, "by": b, "ip": ip, "at": at} for p, g, b, ip, at in logs[aid]]
        out.append(v)
    return out


def made_by_admin(gid):
    """管理者が作った試合か。合言葉で作った試合からは、部屋の共通URL（会場の画面）を奪うことも、
    参加者名の候補（個人の名前）を読むこともできないようにする。"""
    with _conn() as conn:
        row = conn.execute("SELECT created_by FROM games WHERE id = ?", (gid,)).fetchone()
    return row is not None and row[0] == "admin"


def assign_alias(aid, gid, by, ip=None):
    """閲覧用ID aid を試合 gid に向ける（gid=None は未割り当てに戻す）。by は "input"（その試合の入力画面）
    または "admin"。呼び出し側で _lock を取っていること。"""
    aid = norm_id(aid)
    with _conn() as conn:
        row = conn.execute("SELECT game_id FROM aliases WHERE id = ?", (aid,)).fetchone()
        if row is None:
            raise game.RuleError("その閲覧用IDはありません（運営に作成を頼んでください）")
        if gid is not None:
            g = conn.execute("SELECT created_by FROM games WHERE id = ?", (gid,)).fetchone()
            if g is None:
                raise game.RuleError("試合が見つかりません")
            if by != "admin" and g[0] != "admin":
                raise game.RuleError("この試合は閲覧用URLを使えません（運営が作った試合だけが使えます）")
        now = now_jst().isoformat()
        conn.execute("UPDATE aliases SET game_id = ?, updated_at = ? WHERE id = ?", (gid, now, aid))
        conn.execute("INSERT INTO alias_log (alias, prev_game, game_id, by, ip, at) VALUES (?, ?, ?, ?, ?, ?)",
                     (aid, row[0], gid, by, ip, now))
        conn.execute("DELETE FROM alias_log WHERE alias = ? AND id NOT IN"
                     " (SELECT id FROM alias_log WHERE alias = ? ORDER BY id DESC LIMIT ?)", (aid, aid, ALIAS_LOG_KEEP))


def resolve_view(vid):
    """閲覧の ID を (試合ID または None, 閲覧用IDか)。どちらでもなければ (None, False)。"""
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM games WHERE id = ?", (vid,)).fetchone():
            return vid, False
        row = conn.execute("SELECT g.id FROM aliases a LEFT JOIN games g ON g.id = a.game_id"
                           " WHERE a.id = ?", (vid,)).fetchone()
    if row is None:
        return None, False
    return row[0], True


# ===== 参加者名の候補（マスタ） =====
# 管理者画面の CSV（チーム名,参加者名）で全件を置き換える。入力画面で参加者名を保存すると、その名前も加わる
MEMBERS_MAX = 5000      # マスタ全体の件数の上限（入力画面からの追加が無制限に増えないように）
MEMBERS_CSV_MAX = 256 * 1024
TEAM_NAME_MAX = 40


def member_ok(team, name):
    return bool(team) and bool(name) and len(team) <= TEAM_NAME_MAX and game.name_width(name) <= game.NAME_WIDTH


def member_names(team):
    with _conn() as conn:
        return [r[0] for r in conn.execute("SELECT name FROM members WHERE team = ? ORDER BY name", (team,))]


def add_members(team, names):
    """入力画面で保存された名前をマスタに加える（既にあれば何もしない。上限に達したら加えない）。"""
    team = str(team or "").strip()
    names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    with _conn() as conn:
        for n in names:
            if not member_ok(team, n):
                continue
            if conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] >= MEMBERS_MAX:
                break
            conn.execute("INSERT OR IGNORE INTO members (team, name) VALUES (?, ?)", (team, n))


def parse_members_csv(text):
    """CSV（チーム名,参加者名）を読み、(取り込む行, 飛ばした行数) を返す。1行目の見出しは飛ばす（数えない）。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    rows, seen, skipped = [], set(), 0
    for i, rec in enumerate(csv.reader(io.StringIO(text))):
        if not rec or all(not c.strip() for c in rec):
            continue
        team, name = (rec + ["", ""])[0].strip(), (rec + ["", ""])[1].strip()
        if i == 0 and (team, name) == ("チーム名", "参加者名"):
            continue
        if not member_ok(team, name) or len(rec) > 2 and any(c.strip() for c in rec[2:]):
            skipped += 1
            continue
        if (team, name) not in seen:
            seen.add((team, name))
            rows.append((team, name))
    if len(rows) > MEMBERS_MAX:
        raise game.RuleError(f"件数が多すぎます（{MEMBERS_MAX}件まで）")
    return rows, skipped


def replace_members(rows):
    with _conn() as conn:
        conn.execute("DELETE FROM members")
        conn.executemany("INSERT INTO members (team, name) VALUES (?, ?)", rows)


def members_summary():
    with _conn() as conn:
        teams = [{"team": t, "count": c} for t, c in
                 conn.execute("SELECT team, COUNT(*) FROM members GROUP BY team ORDER BY team")]
    return {"teams": teams, "total": sum(t["count"] for t in teams), "max": MEMBERS_MAX}


def members_csv():
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["チーム名", "参加者名"])
    with _conn() as conn:
        w.writerows(conn.execute("SELECT team, name FROM members ORDER BY team, name"))
    return "\ufeff" + buf.getvalue()


# ===== 作成用の合言葉（出題者が /input で試合を作るため） =====
# 管理者画面で設定・変更・解除する。ハッシュだけを meta に置く。未設定なら出題者は作成できない
MAX_GAMES = 100  # 出題者が作れる上限（全試合の数で数える。管理者の作成には効かない）
CODE_KEY = "create_code"


def create_code():
    """{"hash": ..., "updated_at": ...} または None。"""
    with _conn() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (CODE_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def set_create_code(code):
    if code is None:
        with _conn() as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (CODE_KEY,))
        return
    if not PW_MIN <= len(code) <= PW_MAX:
        raise game.RuleError(f"合言葉は{PW_MIN}〜{PW_MAX}文字にしてください")
    value = json.dumps({"hash": hash_password(code), "updated_at": now_jst().isoformat()})
    with _conn() as conn:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (CODE_KEY, value))


def code_status():
    c = create_code()
    return {"set": c is not None, "updated_at": c["updated_at"] if c else None}


# ===== ログイン（署名付き Cookie） =====
SESSION_SECONDS = 24 * 60 * 60
MAX_FAILURES, LOCK_SECONDS, LOCK_MAX = 5, 30, 15 * 60  # 5回で30秒止め、繰り返すたびに倍（最長15分）
TARGET_FAILURES, TARGET_WINDOW, TARGET_LOCK = 50, 10 * 60, 10 * 60  # 対象ごと（接続元を問わず）10分で50回 → 10分止める
ADMIN_COOKIE = "aqlsb_admin"
_failures = {}  # "対象|接続元" -> [試行回数, この時刻まで受け付けない, 止めた回数, 最後の試行の時刻]
_targets = {}   # 対象 -> [試行回数, 数え始めの時刻, この時刻まで受け付けない]
_fail_lock = threading.Lock()
_secret = None


def secret_key():
    global _secret
    if _secret is None:
        env = os.environ.get("SECRET_KEY")
        if env:
            _secret = env.encode()
        else:
            with _conn() as conn:
                row = conn.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()
                if row is None:  # 同時に来ても、先に入った1つを全員が使う
                    conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('secret', ?)", (secrets.token_hex(32),))
                    row = conn.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()
            _secret = row[0].encode()
    return _secret


def _sign(scope, issued, bound):
    """bound: パスワードのハッシュ。パスワード（試合）が変われば古いログインは通らない。"""
    return hmac.new(secret_key(), f"{scope}|{issued}|{bound}".encode(), hashlib.sha256).hexdigest()


def make_token(scope, bound):
    issued = int(time.time())
    return f"{issued}.{_sign(scope, issued, bound)}"


def check_token(token, scope, bound):
    try:
        issued, sig = (token or "").split(".")
        issued = int(issued)
    except ValueError:
        return False
    if time.time() - issued > SESSION_SECONDS:
        return False
    return hmac.compare_digest(sig, _sign(scope, issued, bound))


def input_cookie(gid):
    return f"aqlsb_in_{gid}"


def admin_bound():
    return hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()


def client_ip(request):
    """接続元の IP。プロキシ（CloudFront・nginx）は X-Forwarded-For の後ろに順に IP を足すので、
    後ろから TRUSTED_PROXIES 段だけ戻った位置が利用者の IP。それより前は利用者が自由に書けるので使わない。"""
    chain = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
    chain.append(request.client.host if request.client else "")
    return chain[max(0, len(chain) - 1 - TRUSTED_PROXIES)]


# 失敗の回数は「対象（試合・管理者・作成）× 接続元」ごとに数える。
# 対象だけで数えると、第三者がわざと間違え続けて正しい利用者を締め出せてしまうため。
# IPv6 は1契約に /64 がまるごと割り当てられ、その中でアドレスを替えられるので、/64 を1つの接続元とみなす。
# 試行は照合の前にロックの中で数える（照合の後で数えると、同時に送った試行がすべて判定をすり抜けるため）。
# 成功したら記録を消すので、正しく入れた人の回数は残らない。
# 接続元を替えながらの総当たりに備え、対象ごとにも上限を設ける（10分で50回）。超えたら新しいログインを10分止める
# （ログイン済みの端末はそのまま使える）。
def _source(request):
    ip = client_ip(request)
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:  # ::ffff:192.0.2.1 は IPv4 として扱う
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def _key(key, request):
    return f"{key}|{_source(request)}"


def _throttle(key, request):
    """試行を1回数え、止めている間なら 429。照合の前に呼ぶ。成功したら _succeeded で記録を消す。"""
    now = time.monotonic()
    with _fail_lock:
        if len(_failures) > 10000:  # 記録が増えすぎたら、1時間以上動きのないものを捨てる
            for k in [k for k, e in _failures.items() if e[1] < now and e[3] < now - 3600]:
                del _failures[k]
        t = _targets.get(key)
        if t is None or (now - t[1] > TARGET_WINDOW and now >= t[2]):
            t = _targets[key] = [0, now, 0.0]
        if now < t[2]:
            raise HTTPException(status_code=429, detail="ログインの失敗が続いているため、しばらく受け付けを止めています。時間をおいて試してください")
        k = _key(key, request)
        e = _failures.setdefault(k, [0, 0.0, 0, now])
        if now < e[1]:
            raise HTTPException(status_code=429, detail="パスワードを続けて間違えたため、しばらく待ってから入力してください")
        e[0] += 1
        e[3] = now
        if e[0] >= MAX_FAILURES:  # この試行が外れたら次からは止める（当たれば _succeeded で消える）
            e[2] += 1
            e[0], e[1] = 0, now + min(LOCK_SECONDS * 2 ** (e[2] - 1), LOCK_MAX)
        t[0] += 1
        if t[0] >= TARGET_FAILURES:
            t[2] = now + TARGET_LOCK


def _verify(key, request, check):
    """_throttle で数えてから check() で照合する。混雑（503）で照合まで進まなかった試行は数え直す。"""
    _throttle(key, request)
    try:
        ok = check()
    except HTTPException as e:
        if e.status_code == 503:
            _uncount(key, request)
        raise
    if ok:
        _succeeded(key, request)
    return ok


def _uncount(key, request):
    with _fail_lock:
        e = _failures.get(_key(key, request))
        if e and e[0] > 0:
            e[0] -= 1
        t = _targets.get(key)
        if t and t[0] > 0:
            t[0] -= 1


def _succeeded(key, request):
    with _fail_lock:
        _failures.pop(_key(key, request), None)
        t = _targets.get(key)
        if t and t[0] > 0:
            t[0] -= 1  # 当たった試行は対象ごとの失敗に数えない


def _set_cookie(response, name, token):
    response.set_cookie(name, token, max_age=SESSION_SECONDS, httponly=True, samesite="lax", path=COOKIE_PATH,
                        secure=COOKIE_SECURE)
    _clear_root_cookie(response, name)


def _delete_cookie(response, name):
    response.delete_cookie(name, path=COOKIE_PATH, secure=COOKIE_SECURE, httponly=True, samesite="lax")
    _clear_root_cookie(response, name)


def _clear_root_cookie(response, name):
    """COOKIE_PATH を絞る前の版が Path=/ で出した Cookie を消す（残っていると、ログアウトしてもログインが続く）。"""
    if COOKIE_PATH != "/":
        response.delete_cookie(name, path="/", secure=COOKIE_SECURE, httponly=True, samesite="lax")


def is_admin(request):
    return bool(ADMIN_PASSWORD) and check_token(request.cookies.get(ADMIN_COOKIE), "admin", admin_bound())


def is_input(request, gid):
    h = pw_hash_of(gid)
    return h is not None and check_token(request.cookies.get(input_cookie(gid)), f"in:{gid}", h)


def require_admin(request: Request):
    if not is_admin(request):
        raise HTTPException(status_code=401, detail="管理者としてログインしてください")


def require_input(game_id: str, request: Request):
    gid = norm_id(game_id)
    if pw_hash_of(gid) is None:
        raise HTTPException(status_code=404, detail="試合が見つかりません")
    if not is_input(request, gid):
        raise HTTPException(status_code=401, detail="この試合の入力画面にログインしてください")
    return gid


# ===== 画面 =====
def page(name, static_prefix, status_code=200):
    """静的ファイルへの相対パスは、ページの深さに合わせて差し替える（/score の下でも動くように）。"""
    html = (STATIC / name).read_text(encoding="utf-8").replace("{{STATIC}}", static_prefix)
    return HTMLResponse(html, status_code=status_code)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)


# ミドルウェアは後に登録したものほど外側で動く。no_cache を後に登録し、
# trailing_slash の転送の応答にも安全のためのヘッダが付くようにする
@app.middleware("http")
async def head_as_get(request, call_next):
    """HEAD は GET と同じ処理で答える（FastAPI の GET のルートは HEAD を受けないため。死活監視などが HEAD で確かめる）。
    ルートを選ぶ間だけ GET にし、応答を返す前に HEAD に戻す。HEAD の本文は uvicorn が送らない。"""
    if request.method != "HEAD":
        return await call_next(request)
    request.scope["method"] = "GET"
    try:
        return await call_next(request)
    finally:
        request.scope["method"] = "HEAD"


@app.middleware("http")
async def trailing_slash(request, call_next):
    """末尾の / を外した URL へ、相対パスで転送する（/score の下でも外へ出ない）。
    FastAPI の自動の転送は前に付くパス（/score）を落とした絶対 URL にしてしまうので使わない。"""
    path = request.url.path
    if path != "/" and path.endswith("/") and request.method in ("GET", "HEAD"):
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if name:
            n = len(path) - len(path.rstrip("/"))
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse("../" * n + name + query, status_code=308)
    return await call_next(request)


# ===== 閲覧用 API の応答の使い回し =====
# 閲覧画面は1秒ごとに取りに来るので、端末が多いと同じ試合の同じ応答を何度も作ることになる。
# 作った応答（JSON の文字列）を VIEW_CACHE_TTL 秒だけ使い回す。書き込み（GET・HEAD 以外）があるたびに
# 世代を上げ、世代の違う応答は使わない（操作はすぐ閲覧画面に届く）。作っている間に世代が変わったら保存しない
_view_cache = {}  # 閲覧の ID → (世代, 作った時刻, 本文)
_view_gen = 0
_view_lock = threading.Lock()
VIEW_CACHE_MAX = 512  # 覚えておく ID の数の上限（越えたら全部捨てる）


def view_cache_get(vid):
    if VIEW_CACHE_TTL <= 0:
        return None
    with _view_lock:
        hit = _view_cache.get(vid)
        if hit and hit[0] == _view_gen and time.monotonic() - hit[1] < VIEW_CACHE_TTL:
            return hit[2]
    return None


def view_cache_gen():
    with _view_lock:
        return _view_gen


def view_cache_put(vid, gen, body):
    if VIEW_CACHE_TTL <= 0:
        return
    with _view_lock:
        if gen != _view_gen:
            return
        if len(_view_cache) >= VIEW_CACHE_MAX:
            _view_cache.clear()
        _view_cache[vid] = (gen, time.monotonic(), body)


def view_cache_bump():
    global _view_gen
    with _view_lock:
        _view_gen += 1
        _view_cache.clear()


@app.middleware("http")
async def bump_view_cache(request, call_next):
    """書き込みの操作が終わったら、閲覧用 API の使い回しをやめる（次の取得で作り直す）。"""
    response = await call_next(request)
    if request.method not in ("GET", "HEAD"):
        view_cache_bump()
    return response


@app.middleware("http")
async def no_cache(request, call_next):
    # 画面の更新や得点の変化がすぐ届くよう、ブラウザには毎回サーバーへ確認させる
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache"
    # 安全のためのヘッダ。HSTS は HTTPS で届いたときだけブラウザが従う（サブドメインには広げない）
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    # 他サイトへの埋め込みは、閲覧画面（配信の重ね表示などで使う）以外は禁止する
    if not getattr(request.state, "frame_ok", False):
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    """形や大きさが合わない入力。画面は detail をそのまま出すので文にし、送られた値は返さない。"""
    return JSONResponse({"detail": "入力の形が正しくないか、長すぎます"}, status_code=422)


app.mount("/static", StaticFiles(directory=STATIC), name="static")

# 受け取る値の大きさの上限。項目ごとの細かい上限（切り詰め・エラーの文言）は game.py などで別に確かめるので、
# ここでは、それより十分に大きく、際限のない入力だけを断る値にする
Text = Annotated[str, Field(max_length=1000)]
Url = Annotated[str, Field(max_length=8000)]
FEW = 20  # 一覧の件数の上限


class Login(BaseModel):
    password: Text = ""


@app.get("/")
def index_page():
    return page("index.html", "static")


@app.get("/manual")
def manual_page():
    return page("manual.html", "static")


# --- 管理者 ---
@app.get("/admin")
def admin_page(request: Request):
    if not ADMIN_PASSWORD:
        return HTMLResponse("管理者パスワード（ADMIN_PASSWORD）が設定されていません", status_code=503)
    return page("admin.html" if is_admin(request) else "login.html", "static")


@app.post("/admin/login")
def admin_login(body: Login, request: Request):
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="管理者パスワードが設定されていません")
    if not _verify("admin", request, lambda: hmac.compare_digest(body.password.encode(), ADMIN_PASSWORD.encode())):
        raise HTTPException(status_code=401, detail="パスワードが違います")
    r = JSONResponse({"ok": True})
    _set_cookie(r, ADMIN_COOKIE, make_token("admin", admin_bound()))
    return r


@app.post("/admin/logout")
def admin_logout():
    r = JSONResponse({"ok": True})
    _delete_cookie(r, ADMIN_COOKIE)
    return r


class NewGame(BaseModel):
    id: Text = ""
    password: Text = ""
    title: Text = ""


@app.get("/admin/api/games", dependencies=[Depends(require_admin)])
def admin_list():
    return {"games": list_games()}


@app.post("/admin/api/games", dependencies=[Depends(require_admin)])
def admin_create(body: NewGame):
    with _lock:
        try:
            gid = create_game(body.id, body.password, body.title)
        except game.RuleError as e:
            raise HTTPException(status_code=409, detail=str(e))
    return {"id": gid, "games": list_games()}


@app.delete("/admin/api/games/{game_id}", dependencies=[Depends(require_admin)])
def admin_delete(game_id: str):
    with _lock:
        if not delete_game(norm_id(game_id)):
            raise HTTPException(status_code=404, detail="試合が見つかりません")
    return {"games": list_games()}


class NewView(BaseModel):
    id: Text = ""


ADMIN_VIEW_HISTORY = 10  # 管理者画面に出す割り当て履歴の件数


@app.get("/admin/api/views", dependencies=[Depends(require_admin)])
def admin_views():
    return {"views": list_aliases(ADMIN_VIEW_HISTORY)}


class ViewAssign(BaseModel):
    game_id: Text | None = None


@app.put("/admin/api/views/{view_id}", dependencies=[Depends(require_admin)])
def admin_assign_view(view_id: str, body: ViewAssign, request: Request):
    """管理者による割り当て（合言葉で作った試合にも向けられる）。game_id=None は未割り当てに戻す。"""
    with _lock:
        try:
            assign_alias(view_id, norm_id(body.game_id) if body.game_id else None, "admin", client_ip(request))
        except game.RuleError as e:
            raise HTTPException(status_code=409, detail=str(e))
    return {"views": list_aliases(ADMIN_VIEW_HISTORY)}


@app.post("/admin/api/views", dependencies=[Depends(require_admin)])
def admin_create_view(body: NewView):
    with _lock:
        try:
            aid = create_alias(body.id)
        except game.RuleError as e:
            raise HTTPException(status_code=409, detail=str(e))
    return {"id": aid, "views": list_aliases(ADMIN_VIEW_HISTORY)}


@app.delete("/admin/api/views/{view_id}", dependencies=[Depends(require_admin)])
def admin_delete_view(view_id: str):
    with _lock:
        if not delete_alias(view_id):
            raise HTTPException(status_code=404, detail="閲覧用IDが見つかりません")
    return {"views": list_aliases(ADMIN_VIEW_HISTORY)}


class MembersUpload(BaseModel):
    csv: str = Field("", max_length=1024 * 1024)  # 細かい上限は MEMBERS_CSV_MAX


@app.get("/admin/api/members", dependencies=[Depends(require_admin)])
def admin_members():
    return members_summary()


@app.get("/admin/api/members.csv", dependencies=[Depends(require_admin)])
def admin_members_csv():
    name = f"members-{now_jst():%Y%m%d-%H%M%S}.csv"
    return Response(content=members_csv().encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/admin/api/members", dependencies=[Depends(require_admin)])
def admin_upload_members(body: MembersUpload):
    """CSV（チーム名,参加者名）でマスタを全件置き換える。"""
    if len(body.csv.encode("utf-8")) > MEMBERS_CSV_MAX:
        raise HTTPException(status_code=413, detail="CSV が大きすぎます（256KB まで）")
    try:
        rows, skipped = parse_members_csv(body.csv)
    except game.RuleError as e:
        raise HTTPException(status_code=409, detail=str(e))
    with _lock:
        replace_members(rows)
    return {**members_summary(), "imported": len(rows), "skipped": skipped}


class CreateCode(BaseModel):
    code: Text = ""


@app.get("/admin/api/create-code", dependencies=[Depends(require_admin)])
def admin_code_status():
    return code_status()


@app.put("/admin/api/create-code", dependencies=[Depends(require_admin)])
def admin_set_code(body: CreateCode):
    try:
        set_create_code(body.code)
    except game.RuleError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return code_status()


@app.delete("/admin/api/create-code", dependencies=[Depends(require_admin)])
def admin_clear_code():
    set_create_code(None)
    return code_status()


# --- 出題者の入口（既存の試合へ／合言葉で新しい試合を作る） ---
@app.get("/input")
def input_entry_page():
    return page("input_entry.html", "static")


class UserNewGame(NewGame):
    code: Text = ""


@app.post("/input")
def input_create(body: UserNewGame, request: Request):
    """合言葉が合えば試合を作り、そのままその試合の入力画面にログインした状態にする。"""
    c = create_code()
    if c is None:
        raise HTTPException(status_code=403, detail="いまは新しい試合を作れません（運営が受け付けていません）")
    if not _verify("create", request, lambda: verify_password(body.code, c["hash"])):
        raise HTTPException(status_code=401, detail="合言葉が違います")
    with _lock:
        try:
            gid = create_game(body.id, body.password, body.title, created_by="input")
        except game.RuleError as e:
            raise HTTPException(status_code=409, detail=str(e))
    r = JSONResponse({"id": gid})
    _set_cookie(r, input_cookie(gid), make_token(f"in:{gid}", pw_hash_of(gid)))
    return r


# --- 入力（試合ごとのパスワード） ---
@app.get("/input/{game_id}")
def input_page(game_id: str, request: Request):
    gid = norm_id(game_id)
    if pw_hash_of(gid) is None:
        return page("notfound.html", "../static", status_code=404)
    return page("input.html" if is_input(request, gid) else "login.html", "../static")


@app.post("/input/{game_id}/login")
def input_login(game_id: str, body: Login, request: Request):
    gid = norm_id(game_id)
    h = pw_hash_of(gid)
    if h is None:
        raise HTTPException(status_code=404, detail="試合が見つかりません")
    key = f"in:{gid}"
    if not _verify(key, request, lambda: verify_password(body.password, h)):
        raise HTTPException(status_code=401, detail="パスワードが違います")
    r = JSONResponse({"ok": True})
    _set_cookie(r, input_cookie(gid), make_token(key, h))
    return r


@app.post("/input/{game_id}/logout")
def input_logout(game_id: str):
    r = JSONResponse({"ok": True})
    _delete_cookie(r, input_cookie(norm_id(game_id)))
    return r


class Action(BaseModel):
    type: Text
    team: int | None = None
    seat: int | None = None
    names: list[Text] | None = Field(None, max_length=FEW)
    emblems: list[Url] | None = Field(None, max_length=FEW)
    title: Text | None = None
    custom_target: bool | None = None
    targets: list[int] | None = Field(None, max_length=FEW)
    no_question_limit: bool | None = None
    players: list[Annotated[list[Text], Field(max_length=FEW)]] | None = Field(None, max_length=FEW)
    vacant: list[bool] | None = Field(None, max_length=FEW)
    show_question: bool | None = None
    show_log: bool | None = None
    # 次の部屋の案内（type="guide"）
    guide_show: bool | None = None
    guide_match: Text | None = None
    guide_rooms: list[Text] | None = Field(None, max_length=FEW)
    guide_opponents: list[Text] | None = Field(None, max_length=FEW)
    # 閲覧用IDをこの試合に割り当てる（type="view"）
    view_id: Text | None = None


@app.get("/input/{game_id}/api/state")
def get_full_state(gid: str = Depends(require_input)):
    return snapshot(gid, full=True)


@app.get("/input/{game_id}/api/views")
def get_views(gid: str = Depends(require_input)):
    """閲覧用IDの一覧と、それぞれがいま表示している試合（割り当ての選択肢）。"""
    return {"can_assign": made_by_admin(gid),
            "views": [{"id": v["id"], "game_id": v["game_id"], "updated_at": v["updated_at"]} for v in list_aliases(titles=False)]}


@app.get("/input/{game_id}/api/members")
def get_members(gid: str = Depends(require_input)):
    """参加者名の候補（左右のチーム名と完全一致するマスタの名前）。管理者が作った試合だけに出す。"""
    if not made_by_admin(gid):
        return {"teams": [[], []]}
    state, _ = load(gid)
    return {"teams": [member_names(t["name"]) for t in state["teams"]]}


def touch_input(gid, state):
    """得点の入力（○・×・スルー）の時刻を試合に記録する。"""
    with _conn() as conn:
        conn.execute("UPDATE games SET last_input_at = ? WHERE id = ?", (state["log"][-1]["at"], gid))


def annotate_last(prev, new):
    """判定で記録が1件増えたとき、その記録に判定時刻と判定後の両チームの得点を付ける。"""
    if len(new["log"]) > len(prev["log"]):
        v = game.view(new)
        new["log"][-1]["at"] = now_jst().isoformat()
        new["log"][-1]["scores"] = [t["score"] for t in v["teams"]]
    return new


@app.post("/input/{game_id}/api/action")
def act(a: Action, request: Request, gid: str = Depends(require_input)):
    with _lock:
        # ログインの確認（require_input）はロックの外。待っている間に試合が削除されていたら何もしない
        if pw_hash_of(gid) is None:
            raise HTTPException(status_code=404, detail="試合が見つかりません")
        try:
            state, _ = load(gid)
            if a.type in ("correct", "wrong", "through"):
                if a.type == "through":
                    new = game.through(state)
                else:
                    new = getattr(game, a.type)(state, a.team, a.seat)
                new = annotate_last(state, new)
                push(gid, new)
                touch_input(gid, new)
            elif a.type == "emblems":
                push(gid, game.set_emblems(state, a.emblems))
            elif a.type == "rename":
                push(gid, game.rename(state, a.names or [], a.title))
            elif a.type == "targets":
                push(gid, game.set_targets(state, bool(a.custom_target), a.targets))
            elif a.type == "question_limit":
                push(gid, game.set_question_limit(state, a.no_question_limit))
            elif a.type == "roster":
                new = game.set_roster(state, a.team, a.players, a.vacant)
                push(gid, new)
                if made_by_admin(gid):
                    add_members(new["teams"][a.team]["name"], [n for seat in game.roster(new["teams"][a.team]) for n in seat])
            elif a.type == "display":
                display, _ = load_display(gid)
                for key in DEFAULT_DISPLAY:
                    if getattr(a, key) is not None:
                        display[key] = getattr(a, key)
                save_display(gid, display)
            elif a.type == "guide":
                display, _ = load_display(gid)
                display["guide"] = game.set_guide(display["guide"], a.guide_show, a.guide_match,
                                                  a.guide_rooms, a.guide_opponents)
                save_display(gid, display)
            elif a.type == "view":
                assign_alias(a.view_id or "", gid, "input", client_ip(request))
            elif a.type == "undo":
                pop(gid)
            elif a.type == "reset":
                reset(gid, state)
            else:
                raise game.RuleError("不明な操作です")
        except game.RuleError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except TypeError:  # 必要な項目が無い（team や seat が null など）
            raise HTTPException(status_code=409, detail="操作の指定が不正です")
        return snapshot(gid, full=True)


def export_record(state, exported_at, gid=None):
    """試合記録（JSON）。盤面・勝敗は画面と同じ計算（game.view）から作り、判定の記録は全件を入れる。"""
    v = game.view(state)
    res = v["result"]
    teams = [t["name"] for t in state["teams"]]
    log = []
    for e in state["log"]:
        item = {"q": e.get("q"), "at": e.get("at"), "kind": e["kind"]}
        if e["kind"] != "through":
            item.update(team=e["team"], team_name=teams[e["team"]], seat=e["seat"] + 1,
                        players=[n for n in game.roster(state["teams"][e["team"]])[e["seat"]] if n])
        item["scores"] = e.get("scores")
        log.append(item)
    return {
        "format": "aql-scoreboard-record",
        "format_version": 1,
        "game_id": gid,
        "exported_at": exported_at.isoformat(),
        "title": state.get("title", ""),
        "rules": {"max_questions": state["max_questions"], "no_question_limit": bool(state.get("no_question_limit")),
                  "custom_target": bool(state.get("custom_target")), "targets": game.targets(state)},
        "question": state["question"],
        "result": None if res is None else {**res, "winner_name": None if res["winner"] is None else teams[res["winner"]]},
        "teams": [
            {"name": t["name"], "emblem": t["emblem"], "score": t["score"], "product": game.product(raw), "target": t["target"],
             "seats": [{"seat": i + 1, "players": [n for n in s["players"] if n], "score": s["score"],
                        "cross": s["cross"], "locked": s["locked"], "reach": s["reach"], "vacant": s["vacant"]}
                       for i, s in enumerate(t["seats"])]}
            for t, raw in zip(v["teams"], state["teams"])
        ],
        "log": log,
    }


@app.get("/input/{game_id}/api/export")
def export(gid: str = Depends(require_input)):
    state, _ = load(gid)
    now = now_jst()
    name = f"aql_record_{gid}_{now:%Y%m%d_%H%M%S}.json"
    return JSONResponse(export_record(state, now, gid), headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- 閲覧（認証なし） ---
@app.get("/api/games/{game_id}/state")
async def get_state(game_id: str):
    # 使い回せるときはその場で返す（スレッドに渡さない）。作り直すとき（DB を読む）だけスレッドで動かす
    vid = norm_id(game_id)
    body = view_cache_get(vid)
    if body is None:
        body = await run_in_threadpool(build_state, vid)
    return Response(content=body, media_type="application/json")


def build_state(vid):
    """閲覧用 API の応答（JSON の文字列）を作って覚えておく。"""
    gen = view_cache_gen()
    gid, is_alias = resolve_view(vid)
    if gid is None:
        if not is_alias:
            raise HTTPException(status_code=404, detail="試合が見つかりません")
        # 閲覧用IDはあるが試合が割り当てられていない。閲覧画面は「準備中」を出して待つ
        s = {"waiting": True, "view_id": vid, "version": "waiting"}
    else:
        s = snapshot(gid, full=False)
        if is_alias:
            # 割り当て先が変わったら必ず描き直させる（版番号に試合IDを含める）
            s["version"] = f"{gid}/{s['version']}"
            s["view_id"] = vid
    body = json.dumps(s, ensure_ascii=False, separators=(",", ":")).encode()
    view_cache_put(vid, gen, body)
    return body


# ほかのルートと衝突しないよう最後に登録する
@app.get("/{game_id}")
def viewer_page(game_id: str, request: Request):
    gid, is_alias = resolve_view(norm_id(game_id))
    if gid is None and not is_alias:
        return page("notfound.html", "static", status_code=404)
    request.state.frame_ok = True  # 閲覧画面は他サイトへの埋め込みを許す
    return page("viewer.html", "static")
