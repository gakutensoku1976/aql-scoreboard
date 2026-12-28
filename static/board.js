// 閲覧・入力で共用する描画処理
const Board = (() => {
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  let lastLogLen = null;
  // 席の物理配置に合わせた並び（端末・画面ごとの設定）。swap=チームの左右入れ替え、rev=チームごとに枠を5→1
  let layout = { swap: false, rev: [false, false] };
  let lastRender = null;

  // last: この枠が直前の ○・× の枠なら "correct" / "wrong"、そうでなければ null
  function seatHtml(seat, i, t, controls, showNames, last) {
    // 空席は枠だけ（名前・得点・×・○×ボタンを出さず、リーチ・封鎖の見た目も付けない）
    if (seat.vacant) return `<div class="slot"><div class="no">${i + 1}</div><div class="seat vacant" data-t="${t}" data-s="${i}"></div></div>`;
    const cls = ["seat", seat.locked ? "locked" : "", seat.reach ? "reach" : ""].join(" ");
    const x = "×".repeat(seat.cross);
    const btns = controls ? controls(t, i, seat) : "";
    const names = showNames
      // 名前欄は常に2行分の高さ。1人だけの枠はその上下中央に出す
      ? `<div class="pnames">${(seat.players || []).filter((n) => n).map((n) => `<span><i>${esc(n)}</i></span>`).join("")}</div>` : "";
    // 直前の ○・× で得点が変わった枠は、枠の外側の線と、枠番のバッジ（記号つき）で示す。○ は緑、× は赤。
    // リーチ・封鎖は枠の内側を使うので重ならない。色だけでなく記号でも分かるようにする
    const lastCls = last ? ` last ${last === "correct" ? "ok" : "ng"}` : "";
    const no = last ? `${i + 1}<span class="mk">${last === "correct" ? "○" : "×"}</span>` : `${i + 1}`;
    return `<div class="slot${lastCls}"><div class="no">${no}</div><div class="${cls}" data-t="${t}" data-s="${i}">${names}` +
      `<div class="pt"><i>${seat.score}</i></div><div class="x">${x}</div>${btns}</div></div>`;
  }

  // 並びを変えても枠番・入力先は本来の枠のまま（data-s は本来の番号）
  const seatOrder = (t) => (layout.rev[t] ? [4, 3, 2, 1, 0] : [0, 1, 2, 3, 4]);

  function teamHtml(team, t, res, controls, custom, last) {
    // オプションルール（勝利点の変更）が ON のときは「現在点/勝利点」で表す
    const unit = custom ? `<small class="target">/${team.target}</small>` : "<small>点</small>";
    const win = res && res.winner === t ? " win" : "";
    // どの枠にも名前が無いチームは名前欄ごと省く
    const showNames = team.seats.some((s) => (s.players || []).some((n) => n));
    // エンブレム（学章など）はチーム名の左。外部の画像なので、遷移元を送らず、読み込めなければ消す（render の後で）
    const emblem = team.emblem ? `<img class="emblem" src="${esc(team.emblem)}" alt="" referrerpolicy="no-referrer" decoding="async">` : "";
    return `<section class="team${win}" data-i="${t}"><div class="thead"><div class="tname">${emblem}<span><i>${esc(team.name)}</i></span></div>` +
      `<div class="tscore">${team.score}${unit}</div></div>` +
      `<div class="seats">${seatOrder(t).map((i) => seatHtml(team.seats[i], i, t, controls, showNames, last && last.team === t && last.seat === i ? last.kind : null)).join("")}</div></section>`;
  }

  function logHtml(s) {
    const items = s.log.slice().reverse().map((e) => {
      const q = e.q === undefined ? "" : `Q${e.q} `;
      if (e.kind === "through") return `<li>${q}スルー</li>`;
      const name = esc(s.teams[e.team].name);
      const mark = e.kind === "correct" ? '<span class="ok">○</span>' : '<span class="ng">×</span>';
      return `<li>${q}${name} ${e.seat + 1}枠 ${mark}</li>`;
    });
    return items.length ? items.join("") : "<li>まだ記録がありません</li>";
  }

  // 枠の幅に入りきらない名前（と縦長・横長の画面構成での校名・大きな得点）は、文字の高さを保ったまま横方向に縮めて収める
  function fitNames(root) {
    fitGuide(root);
    for (const el of root.querySelectorAll(".pnames i, .seat .pt i, .tname > span > i")) {
      el.style.transform = "";
      const avail = el.parentElement.clientWidth, w = el.offsetWidth;
      if (w > avail && avail > 0) el.style.transform = `scaleX(${(avail / w).toFixed(3)})`;
    }
  }
  window.addEventListener("resize", () => { if (lastRender) fitNames(lastRender[0]); });
  // Web フォントの読み込みが終わると文字の幅が変わるので、縮め直す
  if (document.fonts) document.fonts.ready.then(() => { if (lastRender) fitNames(lastRender[0]); });

  // 次の部屋の案内（閲覧画面だけ。.guide の要素がある画面に重ねて出す）。
  // 「次は第n試合」と、チームごとに「チーム名 → 部屋（vs 相手）」。部屋が空欄のチームは出さない。並びは画面のチームの並びに合わせる
  // 閲覧者は案内を押す（Esc）と、その端末だけで一時的に閉じられる。閉じている間は画面の下に「次の部屋の案内を表示」の
  // ボタンを出し、それか画面（メニュー・リンク・ボタン以外）を押すと、また出す。案内の中身（試合・部屋・相手・校名）が変わったときも出す
  let guideKey = "", guideDismissed = "", guideLast = null;
  function bindGuide(root, el) {
    el.dataset.bound = "1";
    const reopen = document.createElement("button");
    reopen.type = "button";
    reopen.className = "guide-reopen no-shot";
    reopen.hidden = true;
    reopen.textContent = "次の部屋の案内を表示";
    root.appendChild(reopen);
    const dismiss = () => { guideDismissed = guideKey; el.hidden = true; reopen.hidden = false; };
    const show = () => { guideDismissed = ""; if (guideLast) renderGuide(...guideLast); };
    el.addEventListener("click", dismiss);
    reopen.addEventListener("click", show);
    // 画面を押しても出す（閉じたときの同じ押下・メニュー・リンク・ほかのボタンは除く。メニューが開いているときの
    // 外側の押下はメニューを閉じるだけ。閲覧画面のメニューを閉じる処理より先に見る）
    document.addEventListener("click", (e) => {
      if (reopen.hidden || document.querySelector("details.menu[open]")) return;
      if (e.target.closest(".guide, .menu, a, button, input, select, label, dialog")) return;
      show();
    }, true);
    // メニューが開いているときの Esc はメニューを閉じるだけにする（閲覧画面の Esc の処理より先に見る）
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !el.hidden && !document.querySelector("details.menu[open]")) dismiss();
    }, true);
  }
  function renderGuide(root, s) {
    const el = root.querySelector(".guide");
    if (!el) return;
    if (!el.dataset.bound) bindGuide(root, el);
    const reopen = root.querySelector(".guide-reopen");
    guideLast = [root, s];
    const g = s.display && s.display.guide;
    if (!g || !g.show) { el.hidden = true; el.innerHTML = ""; guideKey = ""; reopen.hidden = true; return; }
    guideKey = JSON.stringify([g.match, g.rooms, g.opponents, s.teams.map((t) => t.name)]);
    if (guideKey === guideDismissed) { el.hidden = true; reopen.hidden = false; return; }
    reopen.hidden = true;
    // 行の分け方は固定（標準・横長は「校名 → 部屋」「（vs 相手）」の2行、縦長は「校名 →」「部屋」「（vs 相手）」の3行）。
    // 行の中では折り返さず、入りきらない行は横に縮める（fitGuide）
    const rows = (layout.swap ? [1, 0] : [0, 1]).filter((i) => g.rooms[i]).map((i) =>
      `<li data-i="${i}"><span class="gmain"><span class="gtl"><span class="gteam">${esc(s.teams[i].name)}</span>` +
      `<span class="garrow" aria-hidden="true">→</span></span><span class="groom">${esc(g.rooms[i])}</span></span>` +
      `${g.opponents[i] ? `<span class="gvs">（vs ${esc(g.opponents[i])}）</span>` : ""}</li>`);
    el.innerHTML = `<div class="gpanel" role="status"><h2>${g.match ? `次は${esc(g.match)}` : "次の試合"}</h2><ul>${rows.join("")}</ul>` +
      `<p class="ghint no-shot">押すと閉じます（この画面だけ。閉じた後は画面を押すとまた出ます）</p></div>`;
    el.hidden = false;
    fitGuide(root);
  }
  // 案内の各行（と見出し）が枠の幅に入りきらないときは、文字の高さを保ったまま横に縮める
  function fitGuide(root) {
    const el = root.querySelector(".guide");
    if (!el || el.hidden) return;
    for (const line of el.querySelectorAll("h2, .gmain, .gvs")) {
      line.style.transform = "";
      const box = line.parentElement, cs = getComputedStyle(box);
      const avail = box.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
      const w = line.scrollWidth;
      if (w > avail && avail > 0) line.style.transform = `scaleX(${(avail / w).toFixed(3)})`;
    }
  }

  function render(root, s, controls) {
    lastRender = [root, s, controls];
    const res = s.result;
    // 並びの設定欄に出すチーム名
    for (const el of document.querySelectorAll(".lname[data-t]")) el.textContent = s.teams[+el.dataset.t].name;
    // 閲覧用APIは、表示OFFの項目（問題数・判定記録）を含まない
    const qc = root.querySelector(".qcount");
    qc.hidden = s.question === undefined;
    // 「40問で終了しない」のときは分母を出さず「第n問」
    if (!qc.hidden) qc.innerHTML = s.no_question_limit ? `第<b>${s.question}</b>問` : `<b>${s.question}</b> / ${s.max_questions}問`;
    const banner = root.querySelector(".banner");
    if (res) {
      banner.textContent = res.winner === null ? `引き分け（${res.reason}）` : `${s.teams[res.winner].name} の勝利（${res.reason}）`;
      banner.classList.add("show");
      // 勝ったチームの色で塗る（引き分けは data-w なし＝従来の色）
      if (res.winner === null) delete banner.dataset.w; else banner.dataset.w = res.winner;
    } else { banner.classList.remove("show"); delete banner.dataset.w; }
    renderGuide(root, s);
    root.querySelector(".teams").innerHTML = (layout.swap ? [1, 0] : [0, 1])
      .map((i) => teamHtml(s.teams[i], i, res, controls, s.custom_target, s.last)).join("");
    // エンブレムは読み込みが終わると場所を取り、読み込めなければ消えるので、どちらでも校名を縮め直す
    for (const img of root.querySelectorAll(".teams img.emblem")) {
      img.onerror = () => { img.remove(); fitNames(root); };
      img.onload = () => fitNames(root);
    }
    fitNames(root);
    const log = root.querySelector(".log");
    log.hidden = s.log === undefined;
    if (log.hidden) { lastLogLen = null; return; }
    log.querySelector("ol").innerHTML = logHtml(s);
    // 新しい判定が入った枠を一瞬強調する
    const last = s.log[s.log.length - 1];
    if (lastLogLen !== null && s.log.length !== lastLogLen && last && last.kind !== "through") {
      const el = root.querySelector(`.seat[data-t="${last.team}"][data-s="${last.seat}"]`);
      if (el) el.classList.add("flash");
    }
    lastLogLen = s.log.length;
  }

  // 一定間隔で状態を取得し、版が変わったときだけ描画する。
  // onHttpError(status) は 401・404 などの応答で呼び、true を返したら取得をやめる。
  // 裏に回ったタブはブラウザがタイマーを間引く（Chrome では1分に1回まで）ので、
  // タブが表に戻った・ウィンドウに焦点が戻った・通信が戻ったときは、次の時刻を待たずにすぐ取りに行く
  function poll(url, onState, intervalMs = 1500, onHttpError = null) {
    let version = null, timer = null, inflight = false, stopped = false;
    const foot = document.querySelector(".foot");
    async function tick() {
      if (stopped || inflight) return;
      clearTimeout(timer);
      inflight = true;
      try {
        const r = await fetch(url, { cache: "no-store" });
        if (r.status === 401 || r.status === 404) {
          if (onHttpError && onHttpError(r.status)) { stopped = true; return; }
          throw new Error(String(r.status));
        }
        const s = await r.json();
        if (s.version !== version) { version = s.version; onState(s); }
        foot.textContent = `更新: ${new Date().toLocaleTimeString("ja-JP")}`;
        foot.classList.remove("stale");
      } catch {
        foot.textContent = "接続できません。再試行しています…";
        foot.classList.add("stale");
      } finally {
        inflight = false;
      }
      if (!stopped) timer = setTimeout(tick, intervalMs);
    }
    const now = () => { if (document.visibilityState === "visible") tick(); };
    document.addEventListener("visibilitychange", now);
    window.addEventListener("focus", now);
    window.addEventListener("online", now);
    window.addEventListener("pageshow", (e) => { if (e.persisted) now(); });  // 戻る・進むでキャッシュから戻ったとき
    tick();
    return { force: (s) => { version = s.version; onState(s); } };
  }

  // 表示モード（ライト／ダーク／SportsManiax）。端末ごとに保存し、未設定ならOSの設定に従う
  const THEME_KEY = "aql-scoreboard-theme";
  function bindTheme(select) {
    let saved = null;
    try { saved = localStorage.getItem(THEME_KEY); } catch {}
    if (saved && ![...select.options].some((o) => o.value === saved)) {
      // なくなった表示モードが保存されている端末は、未設定に戻す
      saved = null;
      delete document.documentElement.dataset.theme;
      try { localStorage.removeItem(THEME_KEY); } catch {}
    }
    select.value = saved || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    select.onchange = () => {
      document.documentElement.dataset.theme = select.value;
      try { localStorage.setItem(THEME_KEY, select.value); } catch {}
    };
  }

  // 画面構成（standard＝標準／portrait＝縦長 9:16／landscape＝横長 16:9。閲覧画面だけ）。端末ごとに保存し、<html data-screen> に反映する。
  // onApply(value) は読み込み時と切り替えのたびに呼ぶ
  const SCREEN_KEY = "aql-scoreboard-screen-viewer";
  function bindScreen(select, onApply) {
    let saved = null;
    try { saved = localStorage.getItem(SCREEN_KEY); } catch {}
    select.value = saved === "portrait" || saved === "landscape" ? saved : "standard";
    const apply = () => {
      document.documentElement.dataset.screen = select.value;
      if (onApply) onApply(select.value);
      if (lastRender) fitNames(lastRender[0]);
    };
    select.onchange = () => {
      try { localStorage.setItem(SCREEN_KEY, select.value); } catch {}
      apply();
    };
    apply();
  }

  // 並びの設定欄（data-layout="swap" / "rev0" / "rev1" のチェック）を key で端末に保存する
  function bindLayout(box, key) {
    try { layout = { ...layout, ...JSON.parse(localStorage.getItem(key) || "{}") }; } catch {}
    const inputs = box.querySelectorAll("input[data-layout]");
    for (const el of inputs) {
      const k = el.dataset.layout;
      el.checked = k === "swap" ? layout.swap : layout.rev[+k.slice(3)];
      el.onchange = () => {
        if (k === "swap") layout.swap = el.checked;
        else layout.rev = layout.rev.map((v, i) => (i === +k.slice(3) ? el.checked : v));
        try { localStorage.setItem(key, JSON.stringify(layout)); } catch {}
        if (lastRender) render(...lastRender);
      };
    }
  }

  // 表示中の得点状況を PNG にしてクリップボードへ（できない環境では保存）。画像の下に撮影日時を入れる。
  // makeNode() は画像にする要素と後片付けの関数 { node, cleanup } を返す
  const pad = (n) => String(n).padStart(2, "0");
  const stamp = (d) => `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  async function renderShot(node, now) {
    // 複製した画像（エンブレム）は読み込みが終わるまで幅が 0 なので、終わるのを待ってから写す（最大3秒）
    const pending = [...node.querySelectorAll("img")].filter((img) => !img.complete)
      .map((img) => new Promise((resolve) => { img.addEventListener("load", resolve, { once: true }); img.addEventListener("error", resolve, { once: true }); }));
    if (pending.length) await Promise.race([Promise.all(pending), new Promise((r) => setTimeout(r, 3000))]);
    const body = getComputedStyle(document.body);
    const muted = getComputedStyle(document.querySelector(".foot")).color;
    const ratio = 2, margin = 16, band = 30;
    const canvas = await htmlToImage.toCanvas(node, {
      backgroundColor: body.backgroundColor, pixelRatio: ratio,
      width: node.offsetWidth + margin * 2, height: node.offsetHeight + margin * 2,
      style: { padding: `${margin}px`, margin: "0", position: "static", left: "auto", top: "auto" },
      // 他サイトの画像（エンブレム）が取り込めないときは透明の画像に置き換え、コピー自体は続ける
      imagePlaceholder: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR4nGNgAAIAAAUAAXpeqz8AAAAASUVORK5CYII=",  // 1x1 の透明な PNG
    });
    const out = document.createElement("canvas");
    out.width = canvas.width;
    out.height = canvas.height + band * ratio;
    const ctx = out.getContext("2d");
    ctx.fillStyle = body.backgroundColor;
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.drawImage(canvas, 0, 0);
    ctx.fillStyle = muted;
    ctx.font = `${13 * ratio}px ${body.fontFamily}`;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillText(`撮影 ${stamp(now)}`, out.width - margin * ratio, canvas.height + (band / 2 - 6) * ratio);
    return new Promise((resolve, reject) => out.toBlob((b) => (b ? resolve(b) : reject(new Error("画像を作れませんでした"))), "image/png"));
  }
  function download(blob, now) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `aql_score_${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}.png`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  }
  // 画像にする部分（見出し・勝敗・両チーム）だけを複製して画面外で組み立てる。
  // 複製の中の drop（○×ボタン・メニューなど）は取り除き、その分の空きも残さない
  function shotStage(root, drop) {
    const node = document.createElement("div");
    node.className = "shot-stage";
    node.style.width = `${root.querySelector(".teams").offsetWidth}px`;
    for (const sel of ["header.bar", ".banner", ".teams"]) node.appendChild(root.querySelector(sel).cloneNode(true));
    node.querySelectorAll(drop).forEach((el) => el.remove());
    node.querySelectorAll(".flash").forEach((el) => el.classList.remove("flash"));
    root.appendChild(node);
    return { node, cleanup: () => node.remove() };
  }

  function bindShot(button, msgEl, makeNode) {
    let timer;
    const say = (text, isError) => {
      msgEl.textContent = text;
      msgEl.classList.toggle("error", !!isError);
      clearTimeout(timer);
      timer = setTimeout(() => { msgEl.textContent = ""; }, 5000);
    };
    button.onclick = async () => {
      button.disabled = true;
      say("画像を作っています…");
      const now = new Date();
      const { node, cleanup } = makeNode();
      const blob = renderShot(node, now).finally(cleanup);
      blob.catch(() => {});
      try {
        if (!navigator.clipboard || !window.ClipboardItem) throw new Error("unsupported");
        // Safari ではクリック中に write を呼ぶ必要があるため、画像は Promise のまま渡す
        await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
        say(`画像をコピーしました（${stamp(now)}）`);
      } catch {
        try {
          download(await blob, now);
          say("この環境ではコピーできないため、画像を保存しました");
        } catch (err) {
          say(`画像を作れませんでした：${err.message}`, true);
        }
      } finally {
        button.disabled = false;
      }
    };
  }

  // 閲覧画面の URL を QR コードにして大きく出す（閲覧画面・入力画面で共用）。
  // QR コードは同梱の qrcode-generator でブラウザ内で作る。ダイアログ（.qrdlg）は初回に作る
  let qrDlg = null;
  function showQr(url, title) {
    if (!qrDlg) {
      qrDlg = document.createElement("dialog");
      qrDlg.className = "qrdlg";
      qrDlg.setAttribute("aria-labelledby", "qrdlg-title");
      qrDlg.innerHTML = '<h2 id="qrdlg-title"></h2><div class="qrbox" role="img"></div><p class="qrurl"></p><button type="button">閉じる</button>';
      qrDlg.querySelector("button").onclick = () => qrDlg.close();
      // 枠の外（背景）を押しても閉じる
      qrDlg.addEventListener("click", (e) => { if (e.target === qrDlg) qrDlg.close(); });
      document.body.appendChild(qrDlg);
    }
    const qr = qrcode(0, "M");
    qr.addData(url);
    qr.make();
    const box = qrDlg.querySelector(".qrbox");
    box.innerHTML = qr.createSvgTag({ cellSize: 4, margin: 16, scalable: true });
    box.setAttribute("aria-label", `QRコード：${url}`);
    qrDlg.querySelector(".qrurl").textContent = url;
    qrDlg.querySelector("h2").textContent = title;
    qrDlg.showModal();
  }

  return { render, poll, esc, bindTheme, bindScreen, bindLayout, bindShot, shotStage, showQr };
})();
