"""AQL 2チーム戦の得点ロジック（状態は dict、関数は新しい dict を返す）。

ルールは aql-principles-and-practices/rules/game-rules.md に従う。
- チーム得点 = 5枠の得点の積（勝利点で頭打ち。勝利点は通常200、オプションでチームごとに変更可）
- 正解: 枠の得点 +1
- 誤答: 枠の得点を1に戻し、×を1つ増やす。×2で封鎖。相手チームの封鎖枠は×1に戻る
- 勝敗: 勝利点到達 / 相手の全枠封鎖 / 規定問題数終了時の得点比較（オプションで規定問題数による終了を外せる）
- 空席（練習・ハンデ戦用）: 選手が座らない枠。得点1・×0のまま動かず、リーチにも封鎖にもならない。
  全枠封鎖は空席以外の枠で判定する。空席の変更は試合開始前（問題数0）だけ
"""

import copy
from urllib.parse import urlsplit

SEATS = 5
WIN_SCORE = 200
PLAYERS_PER_SEAT = 2
NAME_WIDTH = 12  # 全角6文字（半角は1、全角は2として数える）
TARGET_MIN, TARGET_MAX = 2, 99999
QUESTION_HARD_MAX = 999  # 「規定問題数で終了しない」でも、これ以上は進めない（記録が際限なく増えないように）


class RuleError(ValueError):
    pass


def empty_roster():
    return [[""] * PLAYERS_PER_SEAT for _ in range(SEATS)]


TITLE_MAX = 40
EMBLEM_MAX = 2048


def new_state(names=("チームA", "チームB"), max_questions=40, rosters=None, title="",
              custom_target=False, targets=(WIN_SCORE, WIN_SCORE), no_question_limit=False, vacants=None,
              emblems=("", "")):
    rosters = rosters or [empty_roster(), empty_roster()]
    vacants = vacants or [[False] * SEATS, [False] * SEATS]
    return {
        "teams": [
            {"name": n, "emblem": e, "seats": [{"score": 1, "cross": 0, "players": list(p), "vacant": bool(v)}
                                               for p, v in zip(r, vs)]}
            for n, e, r, vs in zip(names, emblems, rosters, vacants)
        ],
        "title": title,
        "custom_target": custom_target,
        "targets": list(targets),
        "no_question_limit": no_question_limit,
        "question": 0,
        "max_questions": max_questions,
        "log": [],
    }


def product(team):
    """5枠の得点の積（頭打ち前）。"""
    total = 1
    for s in team["seats"]:
        total *= s["score"]
    return total


def targets(state):
    """各チームの勝利点。オプションルールが OFF なら両チーム200。古い状態は既定値。"""
    if not state.get("custom_target"):
        return [WIN_SCORE, WIN_SCORE]
    return list(state.get("targets", [WIN_SCORE, WIN_SCORE]))


def team_score(team, target=WIN_SCORE):
    return min(product(team), target)


def is_locked(seat):
    return seat["cross"] >= 2


def is_vacant(seat):
    """空席（選手が座らない枠）か。古い状態にはキーが無いので空席なしとして扱う。"""
    return bool(seat.get("vacant", False))


def vacancies(team):
    return [is_vacant(s) for s in team["seats"]]


def is_reach(team, i, target=WIN_SCORE):
    """その枠が次に正解すると勝利点に届くか。"""
    seat = team["seats"][i]
    if is_locked(seat) or is_vacant(seat):
        return False
    return product(team) // seat["score"] * (seat["score"] + 1) >= target


def result(state):
    """試合が終わっていれば {"winner": 0|1|None, "reason": str}、続行中なら None。"""
    a, b = state["teams"]
    tg = targets(state)
    reason = "勝利点到達" if state.get("custom_target") else "200点到達"
    for idx, t in enumerate((a, b)):
        if product(t) >= tg[idx]:
            return {"winner": idx, "reason": reason}
    for idx, t in enumerate((a, b)):
        if all(is_locked(s) for s in t["seats"] if not is_vacant(s)):
            return {"winner": 1 - idx, "reason": "全枠封鎖"}
    # 「40問で終了しない」が ON のときは規定問題数で終えない（無効になった問題の分を続けて出題できる）
    if not state.get("no_question_limit") and state["question"] >= state["max_questions"]:
        sa, sb = team_score(a, tg[0]), team_score(b, tg[1])
        winner = None if sa == sb else (0 if sa > sb else 1)
        return {"winner": winner, "reason": f"{state['max_questions']}問終了"}
    return None


def _check_question(state):
    if result(state) is not None:
        raise RuleError("試合は終了しています")
    if state["question"] >= QUESTION_HARD_MAX:
        raise RuleError(f"問題数の上限（{QUESTION_HARD_MAX}問）に達しています")


def _check_playable(state, team, seat):
    _check_question(state)
    if team not in (0, 1) or not 0 <= seat < SEATS:
        raise RuleError("チームまたは枠の指定が不正です")
    if is_vacant(state["teams"][team]["seats"][seat]):
        raise RuleError("空席の枠です")
    if is_locked(state["teams"][team]["seats"][seat]):
        raise RuleError("封鎖中の枠です")


def correct(state, team, seat):
    _check_playable(state, team, seat)
    st = copy.deepcopy(state)
    st["teams"][team]["seats"][seat]["score"] += 1
    st["question"] += 1
    st["log"].append({"q": st["question"], "team": team, "seat": seat, "kind": "correct"})
    return st


def wrong(state, team, seat):
    _check_playable(state, team, seat)
    st = copy.deepcopy(state)
    s = st["teams"][team]["seats"][seat]
    s["score"] = 1
    s["cross"] = min(s["cross"] + 1, 2)
    for other in st["teams"][1 - team]["seats"]:
        if is_locked(other):
            other["cross"] = 1
    st["question"] += 1
    st["log"].append({"q": st["question"], "team": team, "seat": seat, "kind": "wrong"})
    return st


def through(state):
    _check_question(state)
    st = copy.deepcopy(state)
    st["question"] += 1
    st["log"].append({"q": st["question"], "kind": "through"})
    return st


def rename(state, names, title=None):
    """チーム名は空欄なら変えない。試合名は title が None でなければ置き換える（空欄で消える）。"""
    st = copy.deepcopy(state)
    if title is not None:
        st["title"] = title.strip()[:TITLE_MAX]
    for t, n in zip(st["teams"], names):
        n = (n or "").strip()[:30]
        if n:
            t["name"] = n
    return st


def check_emblem(url):
    """エンブレム画像の URL を確かめて整えた値を返す。空欄は「なし」。
    https の URL だけを受け付ける（画面は https なので http の画像は読み込めない。javascript: などの URL も、この確認で断る）。
    拡張子は問わない（/image/get/761/... のような URL もある）。画像として読み込めるかは入力画面のブラウザで確かめ、
    閲覧画面でも読み込めなければ表示しない。サーバーからは取りに行かない（内部への接続に悪用されないように）"""
    url = (url or "").strip()
    if not url:
        return ""
    if len(url) > EMBLEM_MAX:
        raise RuleError(f"エンブレムの URL は{EMBLEM_MAX}文字までにしてください")
    try:
        parts = urlsplit(url)
    except ValueError:  # https://[ のように、ホスト名の括弧が閉じていないなど
        raise RuleError("エンブレムの URL の形が正しくありません（https:// で始まる画像の URL にしてください）")
    if parts.scheme.lower() != "https" or not parts.netloc or any(c.isspace() for c in url):
        raise RuleError("エンブレムの URL は https:// で始まる画像の URL にしてください")
    return url


GUIDE_MATCH_MAX, GUIDE_ROOM_MAX, GUIDE_TEAM_MAX = 20, 30, 30


def new_guide():
    """次の部屋の案内（閲覧画面に重ねて出す）。show=表示中か、match=次の試合（例：第5試合）、
    rooms・opponents=チームごとの次の部屋と相手（チームの並びは試合のチーム1・2の順）。"""
    return {"show": False, "match": "", "rooms": ["", ""], "opponents": ["", ""]}


def _line(text, limit):
    # 改行・タブなどの制御文字は空白にして1行にし、前後の空白を除いて上限で切る
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())[:limit]


def set_guide(guide, show=None, match=None, rooms=None, opponents=None):
    """案内を変えた結果を返す。None の項目は変えない。表示するのは、少なくとも1チームの部屋が入っているときだけ。"""
    g = {**new_guide(), **copy.deepcopy(guide or {})}
    if match is not None:
        g["match"] = _line(match, GUIDE_MATCH_MAX)
    for key, value in (("rooms", rooms), ("opponents", opponents)):
        if value is None:
            continue
        if not isinstance(value, list) or len(value) != 2:
            raise RuleError("案内はチームごとに2つ入力してください")
        g[key] = [_line(v, GUIDE_ROOM_MAX if key == "rooms" else GUIDE_TEAM_MAX) for v in value]
    if show is not None:
        if show and not any(g["rooms"]):
            raise RuleError("次の部屋を入力してください")
        g["show"] = bool(show)
    if not any(g["rooms"]):
        g["show"] = False
    return g


def set_emblems(state, emblems):
    """emblems: 2チーム分の画像の URL。空欄はエンブレムなし。"""
    if not isinstance(emblems, list) or len(emblems) != 2:
        raise RuleError("エンブレムの指定が不正です")
    cleaned = [check_emblem(e) for e in emblems]
    st = copy.deepcopy(state)
    for t, e in zip(st["teams"], cleaned):
        t["emblem"] = e
    return st


def emblems_of(state):
    return [t.get("emblem", "") for t in state["teams"]]


def set_targets(state, custom, values=None):
    """オプションルール（勝利点）の ON/OFF と各チームの勝利点を設定する。
    どのチームも、新しい勝利点は現在の得点（頭打ち前の積）より大きくなければならない。
    OFF にするのは両チームを200にするのと同じなので、同じ確認をする。"""
    if custom:
        if not isinstance(values, list) or len(values) != 2:
            raise RuleError("勝利点の指定が不正です")
        try:
            new = [int(v) for v in values]
        except (TypeError, ValueError):
            raise RuleError("勝利点は整数で入力してください")
        for v in new:
            if not TARGET_MIN <= v <= TARGET_MAX:
                raise RuleError(f"勝利点は{TARGET_MIN}〜{TARGET_MAX}の範囲で入力してください")
    else:
        new = [WIN_SCORE, WIN_SCORE]
    for t, v in zip(state["teams"], new):
        if v <= product(t):
            if custom:
                raise RuleError(f"{t['name']}の勝利点は、現在の得点（{product(t)}点）より大きくしてください")
            raise RuleError(f"{t['name']}の得点が{product(t)}点で200点以上のため、オプションルールを解除できません")
    st = copy.deepcopy(state)
    st["custom_target"] = bool(custom)
    if custom:
        st["targets"] = new
    return st


def set_question_limit(state, no_limit):
    """オプションルール「規定問題数で終了しない」の ON/OFF。"""
    st = copy.deepcopy(state)
    st["no_question_limit"] = bool(no_limit)
    return st


def name_width(name):
    """半角（Latin-1 と半角カナ）を1、それ以外を2として数える。画面側の判定と同じ規則。"""
    return sum(1 if ord(c) <= 0xFF or 0xFF61 <= ord(c) <= 0xFF9F else 2 for c in name)


def roster(team):
    return [list(s.get("players", [""] * PLAYERS_PER_SEAT)) for s in team["seats"]]


def set_roster(state, team, players, vacant=None):
    """players: 5枠 × 最大2名の名前。空欄は空文字。
    vacant: 5枠ぶんの空席の指定（None なら変えない）。変更は試合開始前（問題数0）だけ。空席の枠の名前は消す。"""
    if team not in (0, 1) or not isinstance(players, list) or len(players) != SEATS:
        raise RuleError("参加者名の指定が不正です")
    cleaned = []
    for i, seat in enumerate(players):
        if not isinstance(seat, list) or len(seat) > PLAYERS_PER_SEAT:
            raise RuleError(f"{i + 1}枠の参加者は{PLAYERS_PER_SEAT}名までです")
        names = [str(n or "").strip() for n in seat] + [""] * (PLAYERS_PER_SEAT - len(seat))
        for n in names:
            if name_width(n) > NAME_WIDTH:
                raise RuleError(f"「{n}」が長すぎます（全角6文字・半角12文字まで）")
        cleaned.append(names)
    current = vacancies(state["teams"][team])
    if vacant is None:
        vacant = current
    if not isinstance(vacant, list) or len(vacant) != SEATS:
        raise RuleError("空席の指定が不正です")
    vacant = [bool(v) for v in vacant]
    if vacant != current and state["question"] > 0:
        raise RuleError("空席は試合開始前（リセット直後）にだけ変更できます")
    if all(vacant):
        raise RuleError("すべての枠を空席にはできません")
    st = copy.deepcopy(state)
    for seat, names, v in zip(st["teams"][team]["seats"], cleaned, vacant):
        seat["players"] = [""] * PLAYERS_PER_SEAT if v else names
        seat["vacant"] = v
        if v:
            seat["score"], seat["cross"] = 1, 0
    return st


def last_judged(state):
    """直前の判定が ○・× ならその枠と種類 {"team", "seat", "kind": "correct"|"wrong"}。
    スルー・判定なし（リセット直後など）は None。
    画面で「いま得点が変わった枠」を強調するのに使う。取り消すと1つ前の判定の枠に戻る。"""
    log = state.get("log") or []
    if not log or log[-1]["kind"] == "through":
        return None
    return {"team": log[-1]["team"], "seat": log[-1]["seat"], "kind": log[-1]["kind"]}


def view(state):
    """表示用に得点・リーチ・封鎖・勝敗を付け加えた dict。"""
    res = result(state)
    tg = targets(state)
    teams = []
    for t, target in zip(state["teams"], tg):
        seats = [
            # 試合が終わったらリーチは意味を持たないので出さない
            {**s, "players": roster(t)[i], "locked": is_locked(s), "vacant": is_vacant(s),
             "reach": res is None and is_reach(t, i, target)}
            for i, s in enumerate(t["seats"])
        ]
        teams.append({"name": t["name"], "emblem": t.get("emblem", ""), "score": team_score(t, target), "target": target, "seats": seats,
                      "reach": any(s["reach"] for s in seats)})
    return {"title": state.get("title", ""), "custom_target": bool(state.get("custom_target")),
            "no_question_limit": bool(state.get("no_question_limit")),
            "teams": teams, "question": state["question"], "last": last_judged(state),
            "max_questions": state["max_questions"], "log": state["log"][-12:],
            "result": res}
