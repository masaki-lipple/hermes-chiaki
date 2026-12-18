#!/usr/bin/env python3
"""self-health: 毎朝の自己点検（2026-07-10 戸田「なぜ無視される」→再発防止としてGO）。
①listener生存 ②cron生存（前回点検以降のcron.log差分に各スキルの実行痕跡）③台帳鮮度
④listenerが受信・起動を記録したのに処理痕跡が無いイベント（黙殺）の検知。
異常があるときだけ#8902へ警告（正常時は無音＝ログのみ）。決定論・LLM非起動。
cron: 40 8 * * 1-5。
"""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, os.environ.get("HERMES_LIB") or str(Path(__file__).resolve().parents[5]))
from lib import runtime, source  # noqa: E402

JST = dt.timezone(dt.timedelta(hours=9))
STATE = "self_health.json"
GRACE_SEC = 600  # 直近10分のイベントは処理中の可能性＝次回の点検に回す
LOG_EXPECT = {  # cron.logの実行痕跡（毎回必ず1行は出すスキルのみ。stall-scan/silenceは[SILENT]共用のため対象外）
    "chiaki-intake": "[intake]",
    "apply-ruling": "[apply-ruling]",
    "obs-batch": "[obs-batch]",
    "propose-to-approval": "[propose]",
    "typo-scan": "[typo-scan]",
    "chiaki-pdca": "[chiaki-pdca]",
    "sync-notation": "[sync]",
    "task-follow": "[task-follow]",
    "codex-runner": "[codex-runner]",
    "compute-baselines": "[compute-baselines]",
    "convo-memory": "[convo-memory]",
    "daily-summary": "[daily-summary]",
}


def _listener_alive() -> bool:
    """listener生存確認。cron環境はXDG_RUNTIME_DIR等が無くsystemctl --userがバスに繋がれない
    （2026-07-13 8:40 実誤報: listenerは生きていたのに「activeでない」と警告）＝環境を補って照会し、
    それでもダメならプロセス実在（pgrep）で二重確認。"""
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "chiaki-listener.service"],
                           capture_output=True, text=True, timeout=15, env=env)
        if (r.stdout or "").strip() == "active":
            return True
    except Exception:
        pass
    try:
        r = subprocess.run(["pgrep", "-f", "scripts/listener.py"],
                           capture_output=True, text=True, timeout=15)
        return bool((r.stdout or "").strip())
    except Exception:
        return False


def _covers_full_workday(prev: float, now: float) -> bool:
    """点検窓 [prev, now] が「営業日の9:00〜21:30」を丸ごと含むか。含まない窓（週末に基準を
    作り直した直後など）では「全cronの痕跡があるはず」という期待自体が成り立たない＝誤警報になる。"""
    d = dt.datetime.fromtimestamp(prev, JST).date()
    end_d = dt.datetime.fromtimestamp(now, JST).date()
    while d <= end_d:
        noon = dt.datetime(d.year, d.month, d.day, 12, tzinfo=JST).timestamp()
        if runtime.is_jp_workday(noon):
            start = dt.datetime(d.year, d.month, d.day, 9, 0, tzinfo=JST).timestamp()
            end = dt.datetime(d.year, d.month, d.day, 21, 30, tzinfo=JST).timestamp()
            if prev <= start and end <= now:
                return True
        d += dt.timedelta(days=1)
    return False


def _log_missing(st: dict, now: float) -> list[str]:
    """前回点検以降のcron.log差分に、各スキルの痕跡があるか。初回は基準が無い＝オフセットだけ記録。"""
    p = Path(runtime.STATE_DIR) / "cron.log"
    if not p.exists():
        return ["cron.log が存在しない（cron自体が止まっている可能性）"]
    size = p.stat().st_size
    first = "log_offset" not in st
    off = int(st.get("log_offset") or 0)
    if off > size:  # ログが縮んだ（ローテーション等）＝先頭から
        off = 0
    prev = float(st.get("log_checked_ts") or 0)
    st["log_offset"] = size
    st["log_checked_ts"] = now
    # prev=0（旧版の状態ファイル等で基準時刻が無い）も「窓が不明」＝スキップ。
    # 2026-07-12 実発生: 旧版が作った基準に log_checked_ts が無く、ガードを素通りして誤警報11件を投稿した。
    if first or not prev or not _covers_full_workday(prev, now):
        return []  # 窓が営業日を丸ごと含まない＝期待が成り立たない（オフセットの前進のみ）
    with open(p, "rb") as f:
        f.seek(off)
        chunk = f.read().decode("utf-8", "replace")
    return [f"{name} の実行痕跡（{tag}）が前回点検以降のcron.logに無い"
            for name, tag in LOG_EXPECT.items() if tag not in chunk]


def _last_workday_9am(now: float) -> float:
    d = dt.datetime.fromtimestamp(now, JST).date() - dt.timedelta(days=1)
    while not runtime.is_jp_workday(dt.datetime(d.year, d.month, d.day, 12, tzinfo=JST).timestamp()):
        d -= dt.timedelta(days=1)
    return dt.datetime(d.year, d.month, d.day, 9, 0, tzinfo=JST).timestamp()


def _ledger_stale(now: float) -> list[str]:
    up = float(runtime.load_json("task_ledger.json", {}).get("updated_at") or 0)
    if up >= _last_workday_9am(now):
        return []
    when = dt.datetime.fromtimestamp(up, JST).strftime("%m-%d %H:%M") if up else "記録なし"
    return [f"stall-scan の台帳（task_ledger.json）が前営業日9時以降更新されていない（最終更新={when}）"]


def _swallowed(st: dict, now: float) -> list[str]:
    """listenerの受信記録（実行台帳・再設計R1）と処理痕跡の突き合わせ＝「受けたのに黙殺」の検知。
    2026-07-10 a040バグはこの型（listenerは起動・intakeは走査範囲外でnothing new）だった。
    一次判定=台帳のstatusがreceivedから進んでいるか。二次判定=各系の既存状態（カーソル等）。"""
    from lib import ledger
    last = float(st.get("dispatch_ts") or 0)
    horizon = now - GRACE_SEC
    rows = [(eid, r) for eid, r in ledger.load().items()
            if r.get("source") == "listener" and last < float(r.get("at") or 0) <= horizon]
    st["dispatch_ts"] = horizon
    if not rows:
        return []
    items = runtime.load_json("chiaki_intake.json", {"items": {}}).get("items", {})
    cur = runtime.load_json("tuning_cursor.json", {})
    codex = runtime.load_json("codex_threads.json", {"items": {}}).get("items", {})
    pend = runtime.load_json("pending_approvals.json", {"items": {}}).get("items", {})
    ruling_roots = set(pend) | {v.get("source_ts") for v in pend.values()}
    warns = []
    for eid, r in rows:
        ch, ts, owner = r.get("ch") or "", r.get("ts") or "", r.get("owner") or ""
        thread = r.get("thread_root") or ""
        if (r.get("status") or "received") != "received":
            continue  # 台帳に処理記録あり＝OK
        ok = True
        if owner == "intake":
            if thread in ruling_roots:  # 裁定スレッド内の発話（GO等）はapply-rulingの領分＝対象外
                continue
            ok = ts in items or float(cur.get(ch, 0)) >= float(ts or 0)
        elif owner == "codex":
            t = codex.get(thread)
            ok = (not t) or float(t.get("last_seen_ts") or 0) >= float(ts or 0)
        # owner == "apply" は裁定の状態遷移が多岐＝台帳status(ruled)以外はここでは監査しない
        if not ok:
            when = dt.datetime.fromtimestamp(float(r.get("at") or 0), JST).strftime("%m-%d %H:%M")
            warns.append(f"listenerが受信・起動したのに処理痕跡が無い: {when}のイベント"
                         f"（{owner}・ch={ch}・ts={ts}）")
    return warns


def _apply_stale(now: float) -> list[str]:
    """裁定系（apply）の監査（2026-07-21 監査③: 従来はowner=applyを一律監査除外＝完了追跡が
    本当に故障しても検知できなかった）。完了追跡が動くべきスレッド（awaiting_completion）の
    受信行が3日以上終端されていなければ警告する。傍観者の発話等は完了時の掃除で終端される。"""
    from lib import ledger
    pend = runtime.load_json("pending_approvals.json", {"items": {}}).get("items", {})
    tracking = {v.get("source_ts") for v in pend.values()
                if v.get("status") == "awaiting_completion"}
    warns = []
    for eid, r in ledger.load().items():
        if (r.get("owner") == "apply" and (r.get("status") or "received") == "received"
                and now - float(r.get("at") or 0) > 72 * 3600
                and r.get("thread_root") in tracking):
            warns.append(f"完了追跡が3日以上反応していない可能性: ch={r.get('ch')} ts={r.get('ts')}")
    return warns


_RULING_WORDS = {"go", "ok", "おk", "おけ", "ゴー", "承認", "了解", "りょうかい", "よし", "いいね",
                 "却下", "ng", "見送り", "ボツ", "やめ"}


def _ruling_swallowed(now: float) -> list[str]:
    """裁定発話（GO/却下等）が受信のまま処理されていない検知（2026-07-24 Issue「10. 運用の磨き」＝
    監査レビューの残死角）。2日自動失効の導入で、GOの黙殺が無警告のまま失効へ流れ得るため、
    apply所有のreceived行のうち本文が裁定語だけのものは30分で警告する。"""
    from lib import ledger
    warns = []
    for eid, r in ledger.load().items():
        if r.get("owner") != "apply" or (r.get("status") or "received") != "received":
            continue
        age = now - float(r.get("at") or 0)
        if not 1800 < age < 3 * 86400:
            continue  # 30分以内=処理中の可能性。3日超=失効・掃除済みの残骸でノイズ
        t = re.sub(r"<@U[A-Z0-9]+>", "", r.get("text") or "").strip(" 　。、！!.?？\n\r\t").lower()
        if t and t in _RULING_WORDS:
            warns.append(f"裁定発話「{t}」が30分以上処理されていない: ch={r.get('ch')} ts={r.get('ts')}")
    return warns


_PENDING_WARNED: list = []  # 警告の記録は#8902への投稿成立後（先書きは投稿失敗で警告が永久消失する）


def _listener_deaf(now: float) -> list[str]:
    """プロセスは生きているのに受信していないlistener（ゾンビ接続）の検知（2026-12-16 実障害:
    12/7の再起動後9日間イベント0件・即時応答が全滅していたが、_listener_aliveはプロセスの有無しか
    見ないため点検に出なかった）。①受信ハートビートが前営業日9時より古い ②前営業日以降の戸田さんの
    発話が定期走査でしか拾われていない（listener由来の受信記録が0件）のどちらかで警告する。"""
    from lib import ledger
    start = _last_workday_9am(now)
    warns = []
    hbj = runtime.load_json("listener_heartbeat.json", {})
    hb = float(hbj.get("at") or 0)
    if hb and hb < start:
        when = dt.datetime.fromtimestamp(hb, JST).strftime("%m-%d %H:%M")
        warns.append(f"listenerがイベントを受信していない（最後の受信={when}）。"
                     "プロセスは動いていても接続が死んでいる可能性があります")
    # ②は「発話の投稿時刻」で数え、listenerの今の起動より前の発話は除く（2026-12-17 誤警告: 台帳の
    # 最終更新時刻で数えたため、修正前の停止期間の発話2件を修正後に処理した分が引っかかった）
    since = max(start, float(hbj.get("started") or 0) + 60)
    rows = []
    for r in ledger.load().values():
        try:
            posted = float(r.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if r.get("actor") == runtime.TODA and posted >= since:
            rows.append(r)
    if not warns and len(rows) >= 2 and not any(r.get("source") == "listener" for r in rows):
        warns.append(f"前営業日以降の戸田さんの発話{len(rows)}件がすべて定期走査でしか拾われておらず、"
                     "listener（即時応答）経由の受信が0件です")
    # 接続の空回り・接続死によるlistenerの自動再起動の回数（2026-12-18: 毎日04:2x頃に空回りが起きていた）。
    # 自動で直っていても、1日に何度も起きているなら原因の調査が要る
    restarts = [r for r in runtime.read_jsonl("listener_restarts.jsonl") if float(r.get("at") or 0) >= start]
    if len(restarts) >= 10:
        warns.append(f"listenerが前営業日以降{len(restarts)}回自動で再起動している"
                     f"（直近の理由: {restarts[-1].get('reason', '不明')}）。接続が安定していない可能性があります")
    return warns


def _llm_dead(now: float) -> list[str]:
    """Anthropic API（Haiku/Opus＝課金側）の全滅検知（2026-08-06 実障害: クレジット残高切れで
    8/3から3日間、誤字スキャン停止・リマインド/PDCA文面の固定文化に気づけなかった）。
    前営業日9時以降の呼び出しが3回以上あり全て失敗なら警告（理由の本文つき）。"""
    start = _last_workday_9am(now)
    usage = [r for r in runtime.read_jsonl("llm_usage.jsonl") if float(r.get("ts") or 0) >= start]
    warns = []
    rows = [r for r in usage if r.get("fn") in ("haiku", "opus")]
    if len(rows) >= 3 and all(not r.get("ok") for r in rows):
        note = (rows[-1].get("note") or "不明")[:120]
        warns.append(f"Anthropic API呼び出しが前営業日から全滅している（{len(rows)}回連続失敗・"
                     f"直近の理由: {note}）。クレジット残高またはAPIキーの確認が必要です")
    # GPT経路（ChatGPTサブスク）も同じ基準で監視（2026-10-28 実障害: 提供モデルの入れ替わりで
    # 9/30から約4週間Haiku代替のまま運転＝この点検の対象外だったため気づけなかった）
    gp = [r for r in usage if r.get("fn") == "gpt"]
    if len(gp) >= 3 and all(not r.get("ok") for r in gp):
        note = (gp[-1].get("note") or "不明")[:120]
        warns.append(f"GPT経路（ChatGPTサブスク）が前営業日から全滅しておりHaiku代替で運転中"
                     f"（{len(gp)}回連続失敗・直近の理由: {note}）")
    return warns


def _promises_broken(now: float) -> list[str]:
    """約束の履行チェック（整合パック14・2026-07-29 戸田GO）。「このスレッドに報告します」型の
    定型約束（promises.jsonl・intake/codex-runnerが発行、報告投稿時にfulfillを記録）が期限を過ぎて
    未履行なら警告する。fulfill/warnedは約束の発行時刻以降のものだけ有効＝同一スレッドの2回目以降の
    約束（continue指示）が過去の履行にマスクされない（2026-07-29 敵対検証で確定した穴）。"""
    rows = runtime.read_jsonl("promises.jsonl")
    fulfills = [r for r in rows if r.get("kind") == "fulfill"]
    warneds = [r for r in rows if r.get("kind") == "warned"]
    warns = []
    for r in rows:
        if r.get("kind") != "codex_report":
            continue
        at = float(r.get("at") or 0)

        def _covers(x):
            return (x.get("ch") == r.get("ch") and x.get("root") == r.get("root")
                    and float(x.get("at") or 0) >= at)

        if (any(_covers(f) for f in fulfills) or any(_covers(w) for w in warneds)
                or now < float(r.get("due") or 0)):
            continue
        warns.append(f"「このスレッドに報告します」が期限を過ぎて未履行: ch={r.get('ch')} "
                     f"thread={r.get('root')}（Codexの実行かキューの詰まりを確認）")
        _PENDING_WARNED.append({"kind": "warned", "ch": r.get("ch"), "root": r.get("root")})
        warneds.append({"ch": r.get("ch"), "root": r.get("root"), "at": now})  # 同一実行内の重複防止
    return warns


def main() -> None:
    now = runtime.now_ts()
    st = runtime.load_json(STATE, {})
    warns = []
    if not _listener_alive():
        warns.append("chiaki-listener.service が active でない（即時応答が全停止＝要再起動）")
    warns += _log_missing(st, now)
    warns += _ledger_stale(now)
    warns += _swallowed(st, now)
    warns += _apply_stale(now)
    warns += _ruling_swallowed(now)
    warns += _promises_broken(now)
    warns += _llm_dead(now)
    warns += _listener_deaf(now)
    runtime.save_json(STATE, st)
    if not warns:
        print("[self-health] ok")
        return
    body = "\n".join(f"• {w}" for w in warns)
    text = (f"<@{runtime.TODA}>\n毎朝の自己点検で異常を検知しました。\n\n{body}\n\n"
            "Claude Codeのセッションで原因を調査・修正してください。")
    posted = None
    try:
        posted = source.post_message(runtime.CH_CHIAKI_MGMT, text)
    except Exception as e:
        print(f"[self-health] post failed: {e}")
    if isinstance(posted, dict) and (posted.get("ts") or posted.get("dry")):
        # 警告が実際に届いたときだけwarned化＝投稿失敗なら翌朝もう一度警告（先書き禁止の型）
        for w in _PENDING_WARNED:
            runtime.append_jsonl("promises.jsonl", {**w, "at": now})
    _PENDING_WARNED.clear()
    print(f"[self-health] warns={len(warns)}")


if __name__ == "__main__":
    main()
