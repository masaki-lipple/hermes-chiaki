#!/usr/bin/env python3
"""event-listener: Slack Socket Mode でスレッド返信を即時受信し、決定論 apply-ruling を起動する。

会話エージェントは一切使わない（安全）。受信イベントが pending に関係するスレッド
（#8902 の提案スレッド／#5035・#a027 の対象スレッド）への返信のときだけ apply-ruling を即実行。
crontab の apply-ruling とは flock で排他（二重処理なし）。常駐デーモン（systemd user service）。
依存: slack_sdk（builtin Socket Mode＝stdlib のみで websocket 接続）。
"""
import fcntl
import os
import re
import sys
import threading
from pathlib import Path
sys.path.insert(0, os.environ.get("HERMES_LIB") or str(Path(__file__).resolve().parents[5]))
from lib import ledger, runtime  # noqa: E402

LOCK_PATH = "/tmp/chiaki_apply.lock"  # crontab の flock と共有


import datetime as _dt
import logging as _logging
import time as _time

# 受信のハートビートと見張り（2026-12-16 実障害: 12/7のVPS再起動後、プロセスは生きて「接続済み」なのに
# 9日間イベントを1件も受け取っていなかった＝即時応答が全滅し、定期走査（9〜19時・5分毎）だけで動いていた。
# self-healthはプロセスの生死しか見ておらず検知できなかった）
_STARTED = _time.time()
_LAST_EVENT = {"at": _STARTED, "written": 0.0}
_DEAF_SEC = 2 * 3600  # 平日の営業時間にこの間なにも受信しなければ接続死とみなす
# 再接続の空回り（2026-12-18 判明: 毎日04:2x頃から「接続→5秒で切断→再接続」を約5秒おきに数千回繰り返し、
# その間ほぼ受信できていなかった。プロセスを起動し直すと即正常に戻る）＝この回数以上を窓内で見たら再起動
_STORM_COUNT = 6
_STORM_WINDOW = 120.0
_SESSIONS: list = []


def _restart(reason: str) -> None:
    """プロセスを終了してsystemd（Restart=always）に新しい接続で起こし直してもらう。理由は記録に残す
    （self-healthが1日の再起動回数を見る）。"""
    print(f"[listener] {reason}＝再起動する", flush=True)
    try:
        runtime.append_jsonl("listener_restarts.jsonl", {"at": _time.time(), "reason": reason})
    except Exception:
        pass
    os._exit(1)


def _beat() -> None:
    now = _time.time()
    _LAST_EVENT["at"] = now
    if now - _LAST_EVENT["written"] > 60:  # 書き込みは1分に1回まで
        _LAST_EVENT["written"] = now
        try:
            runtime.save_json("listener_heartbeat.json", {"at": now, "started": _STARTED})
        except Exception:
            pass


def _note_session() -> None:
    """slack_sdkが新しい接続を張るたびに呼ばれる。短時間に何度も張り直していたら空回り＝再起動。"""
    now = _time.time()
    _SESSIONS.append(now)
    while _SESSIONS and now - _SESSIONS[0] > _STORM_WINDOW:
        _SESSIONS.pop(0)
    if len(_SESSIONS) >= _STORM_COUNT:
        _restart(f"{int(_STORM_WINDOW)}秒間に{len(_SESSIONS)}回の接続の張り直し（空回り）")


class _SessionCounter(_logging.Handler):
    """slack_sdk.socket_modeのログから「新しい接続が確立した」を数える（ライブラリ本体には手を入れない）。"""

    def emit(self, record) -> None:
        try:
            if "A new session has been established" in record.getMessage():
                _note_session()
        except Exception:
            pass


def _watchdog() -> None:
    """平日9〜19時（JST）に_DEAF_SEC以上なにも受信しなければプロセスを終了し、systemd（Restart=always）に
    新しい接続で起こし直してもらう。参加チャンネルは20以上あり、営業時間に2時間無音は通常ありえない。"""
    jst = _dt.timezone(_dt.timedelta(hours=9))
    while True:
        _time.sleep(300)
        d = _dt.datetime.now(jst)
        if d.weekday() < 5 and 9 <= d.hour < 19 and _time.time() - _LAST_EVENT["at"] > _DEAF_SEC:
            _restart(f"{int((_time.time() - _LAST_EVENT['at']) / 60)}分間なにも受信していない（接続死）")


def _accept_event(ev: dict) -> bool:
    """入口の絞り込み: 人の通常投稿（message/app_mention・subtype無し）だけを後段へ通す。
    bot_idがあっても戸田さん本人の投稿は通す（2026-12-16: Grok Build等のアプリが戸田さんの代わりに
    送る投稿＝user=戸田・app_id付き。アプリ経由でbot_idが付く場合に黙殺されないように）。"""
    if ev.get("type") not in ("message", "app_mention") or ev.get("subtype"):
        return False
    if ev.get("bot_id") and ev.get("user") != runtime.TODA:
        return False
    return ev.get("user") != runtime.CHIAKI_SELF


def _mentions_only_others(text: str) -> bool:
    """@メンションがあり、そのどれもChiaki AI宛でない＝他メンバー宛の会話（2026-08-07 戸田
    「Yu MatsunagaへのメンションをなぜかChiaki AIが返してくる」＝会話発のCodex登録スレッドが
    業務スレッドと同居し、戸田→松永の会話にChiaki AIが割り込んでいた）。"""
    ids = set(re.findall(r"<@(U[A-Z0-9]+)>", text or ""))
    return bool(ids) and runtime.CHIAKI_SELF not in ids
WATCH_MGMT = runtime.CH_CHIAKI_MGMT            # 戸田さんの裁定（提案スレッド）

# apply-ruling の main を読み込む（このプロセス内で実行。__main__ では起動しない）
_AR = os.path.join(os.environ["HERMES_PROFILE_DIR"], "skills/lipple/apply-ruling/scripts/run.py")
_g = {"__file__": _AR, "__name__": "apply_ruling_mod"}
exec(compile(open(_AR).read(), _AR, "exec"), _g)
_apply_main = _g["main"]


def _run_apply():
    """flock を取って apply-ruling を実行（crontab と排他）。"""
    with open(LOCK_PATH, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            _apply_main()
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
            sys.stdout.flush()


# chiaki-intake（@メンション/指摘＝issue/rule 振り分け・質問は回答）も即時起動
_INTAKE = os.path.join(os.environ["HERMES_PROFILE_DIR"], "skills/lipple/chiaki-intake/scripts/run.py")
_gi = {"__file__": _INTAKE, "__name__": "chiaki_intake_mod"}
exec(compile(open(_INTAKE).read(), _INTAKE, "exec"), _gi)
_intake_main = _gi["main"]
INTAKE_LOCK = "/tmp/chiaki_intake.lock"


def _run_intake():
    """flock を取って chiaki-intake を実行（crontab と排他）。"""
    with open(INTAKE_LOCK, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            _intake_main()
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
            sys.stdout.flush()  # journalの時刻を実行時刻に揃える（バッファ滞留で次イベント時に吐かれる）


def _is_relevant(ch: str, thread_ts: str) -> bool:
    """その返信が pending に関係する（＝apply-ruling が見るべき）スレッドか。"""
    if not thread_ts:
        return False
    items = runtime.load_json("pending_approvals.json", {"items": {}}).get("items", {})
    if not items:
        return False
    if ch == WATCH_MGMT:
        return thread_ts in items                      # #8902 提案スレッド＝戸田さんの裁定
    # 対象スレッド（完了報告）＝チャンネル決め打ちをやめ、裁定台帳の source_channel/source_ts と照合
    # （2026-07-10 横断点検: 固定2ch(#5035/#a027)のままで、a0xx系スレッドへの修正依頼の完了報告が
    # 夜間は翌朝のcronまで待たされていた＝intake窓口と同じ「固定リストの破れ」）
    return any(it.get("source_ts") == thread_ts and it.get("source_channel") == ch
               for it in items.values())


def _is_intake_thread(ch: str, thread_ts: str) -> bool:
    """その返信が chiaki-intake の確認待ち（awaiting_confirm）または起票直後（filed・24h）の
    スレッドか＝確認ターン/続き依頼を即時起動（R2: intakeの窓口条件と揃える）。"""
    if not thread_ts:
        return False
    items = runtime.load_json("chiaki_intake.json", {"items": {}}).get("items", {})
    now = runtime.now_ts()
    followup = _gi.get("_FILED_FOLLOWUP_SEC", 24 * 3600)
    for it in items.values():
        if it.get("channel") != ch or it.get("thread_root") != thread_ts:
            continue
        if it.get("status") == "awaiting_confirm":
            return True
        if (it.get("status") == "filed"
                and now - float(it.get("proposed_at") or 0) < followup):
            return True
    return False


def _is_codex_thread(ch: str, thread_ts: str) -> bool:
    """その返信が codex-runner の報告スレッドか＝対話（継続実装/質問/反映依頼）を即時起動。
    チャンネルは台帳に記録されたものと照合（2026-07-13 監査: #8902決め打ちだと#5902等の
    会話スレッド発の依頼スレッドが対話として扱われない）。"""
    if not thread_ts:
        return False
    t = runtime.load_json("codex_threads.json", {"items": {}}).get("items", {}).get(thread_ts)
    return bool(t and t.get("status") != "closed" and (t.get("channel") or WATCH_MGMT) == ch)


def _run_codex_runner():
    """codex-runner を切り離した子プロセスで起動（Codex 実行は最長30分＝listener を塞がない。
    多重起動は runner 内部の flock が防ぐ）。"""
    import subprocess
    script = os.path.join(os.environ["HERMES_PROFILE_DIR"], "scripts/codex_runner.py")
    subprocess.Popen([sys.executable, script],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


_DEDUP_LOCK = threading.Lock()


def _dup(key: str) -> bool:
    """同一発話(ch:ts)の重複を弾く（直近500保持）。10並列ワーカーのため lock で read-modify-write を直列化。
    第二の冪等性ガード（intake の items/(ch,ts)・cursor、apply の status）が本筋で、これは一次フィルタ。"""
    if not key:
        return False
    with _DEDUP_LOCK:
        st = runtime.load_json("processed_events.json", {"ids": []})
        ids = st.get("ids", [])
        if key in ids:
            return True
        ids.append(key)
        st["ids"] = ids[-500:]
        runtime.save_json("processed_events.json", st)
        return False


def _settle_after_boot(min_uptime: float = 120.0) -> None:
    """OS起動直後はネットワークが落ち着く前に接続してしまう（2026-12-07: 起動9秒後に接続→最初の
    ping応答を受ける前に接続が死に、slack_sdkの「無応答なら再接続」判定は一度も応答を受けていない接続には
    効かないため、9日間ゾンビ化した）。起動から2分経つまで待ってから接続する。"""
    try:
        up = float(open("/proc/uptime").read().split()[0])
        if up < min_uptime:
            print(f"[listener] OS起動から{int(up)}秒＝ネットワークの安定を待って接続", flush=True)
            _time.sleep(min_uptime - up)
    except Exception:
        pass


def main():
    import logging
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse
    from slack_sdk.web import WebClient

    # 接続の張り直し・切断をjournalに残す（従来はINFOが捨てられ、何が起きたか後から追えなかった）
    sm_log = logging.getLogger("slack_sdk.socket_mode")
    sm_log.setLevel(logging.INFO)
    if not sm_log.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("[socket-mode] %(levelname)s %(message)s"))
        sm_log.addHandler(h)
        sm_log.addHandler(_SessionCounter())
    _settle_after_boot()

    client = SocketModeClient(
        app_token=os.environ["SLACK_APP_TOKEN"],
        web_client=WebClient(token=os.environ["SLACK_BOT_TOKEN"]),
    )

    def handle(c, req):
        # まず ack（再送防止）
        try:
            c.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        except Exception:
            pass
        _beat()  # 何であれ受信した＝接続は生きている
        if req.type != "events_api":
            return
        ev = (req.payload or {}).get("event", {}) or {}
        etype = ev.get("type")
        if not _accept_event(ev):
            return
        if ev.get("user") == runtime.TODA:
            # 戸田さんの投稿は受信のたびに1行記録（どのアプリ経由か＝即時応答の届き方を後から確認できる）
            print(f"[listener] recv toda {etype} ch={ev.get('channel')} ts={ev.get('ts')} "
                  f"app={ev.get('app_id') or '-'} bot={ev.get('bot_id') or '-'}", flush=True)
        ch, tts, user = ev.get("channel"), ev.get("thread_ts"), ev.get("user")
        # 戸田→他メンバー宛のみ（@松永等・Chiaki宛なし）の発話には全経路で応答しない
        # （2026-08-07 戸田「また干渉してくる」＝Codex経路は塞いだが、同スレッドに確認ターンが
        # 残っていてintakeの確認ターン最優先ルーティングが@松永宛の会話を拾い続けた）
        if user == runtime.TODA and etype == "message" and _mentions_only_others(ev.get("text") or ""):
            return
        # 何をするか先に決め、actionable な時だけ event_id で重複排除（message/app_mention の二重も吸収）。
        # 戸田さんの明示的な @メンションは intake 最優先（監査確定：促しスレッド内の @メンションが
        # _is_relevant で apply-ruling に回り黙殺されていた）。メンション無しの裁定返信は従来どおり apply。
        action = None
        if user == runtime.TODA and _is_intake_thread(ch, tts):
            # 確認ターン進行中のスレッドは窓口が最優先＝同じスレッドがCodex報告台帳に登録されても
            # 承認（「それもOK」）を宙吊りにしない（2026-07-14 レビュー確定バグ）
            action = "intake"
        elif user == runtime.TODA and _is_codex_thread(ch, tts):
            action = "codex"   # Codex 報告スレッド内は @メンション無し/Chiaki宛を対話として扱う
            # （他メンバー宛のみの発話は上の全経路ガードで除外済み）
        elif user == runtime.TODA and etype == "app_mention":
            # メンション付きでも裸の裁定語（GO/OK/却下等）は apply-ruling の領分。intake側は
            # _is_bare_ruling でスキップするため、ここで intake へ回すとイベント到着順次第で
            # 裁定が翌営業朝の cron まで黙殺される（2026-07-14 レビュー確定バグ＝非決定の握りつぶし）
            if _is_relevant(ch, tts) and _gi.get(
                    "_is_ruling_message", _gi.get("_is_bare_ruling", lambda t: False))(ev.get("text") or ""):
                action = "apply"
            else:
                action = "intake"
        elif _is_relevant(ch, tts):
            # Chiaki宛メンション付きの非裁定発話は会話（intake）へ（2026-08-07 実バグ:
            # message/app_mentionの二重配信でmessageが先に届くとこの分岐がapplyへ流し、
            # 失効スレッドの「これも指摘で！」が会話に到達しないままsweepで終端された）
            if (user == runtime.TODA and f"<@{runtime.CHIAKI_SELF}>" in (ev.get("text") or "")
                    and not _gi.get("_is_ruling_message", _gi.get("_is_bare_ruling",
                                                                  lambda t: False))(ev.get("text") or "")):
                action = "intake"
            else:
                action = "apply"
        elif user == runtime.TODA and (ch in (runtime.CH_CHIAKI_MGMT, runtime.CH_CHIAKI_PDCA)
                                       or _is_intake_thread(ch, tts)):
            action = "intake"
        elif etype == "app_mention" and user:
            # 戸田さん以外の @Chiaki AI ＝ intake がエスカレーション（受領＋戸田さんへ引き継ぎ）で処理
            action = "intake"
        if not action:
            return
        # ch:ts で統一＝同一発話の message と app_mention は同一鍵で1回に畳む（event_id は両者で別＝素通りする）
        if _dup(f"{ch}:{ev.get('ts')}"):
            return
        # 受信・起動の事実を実行台帳へ（再設計R1→R2ではこれが処理の一次ソース）。
        # text も保存＝intake が台帳行から候補を作れる（処理時は Slack の現物を読み直す＝権威は Slack）。
        # self-health が毎朝「受けたのに処理痕跡が無い」黙殺を検知する突き合わせ元でもある。
        # 既に台帳に行がある発話（cronが先に処理・Slackの遅延再配送）は received で上書きしない
        # （2026-07-23 監査レビュー: cron先行のruled/消費開始クレームを後着のreceivedが後勝ちで消し、
        # R3冪等の根拠が退行し得た。台帳は同idの新しい行が勝つマージのため書かないのが正）
        eid = ledger.event_id(ch, ev.get("ts") or "")
        if not ledger.entry(eid).get("status"):
            ledger.record(eid, source="listener",
                          actor=user or "", ch=ch, thread_root=tts or "", ts=ev.get("ts") or "",
                          text=(ev.get("text") or "")[:2000],
                          kind={"apply": "ruling", "codex": "codex"}.get(action, "intake"),
                          owner={"apply": "apply", "codex": "codex"}.get(action, "intake"),
                          status="received")
        try:
            if action == "apply":
                print(f"[listener] ruling event ch={ch} thread={tts} -> apply-ruling", flush=True)
                _run_apply()
            elif action == "codex":
                print(f"[listener] codex thread reply ch={ch} thread={tts} -> codex-runner (即時)", flush=True)
                _run_codex_runner()
            else:
                print(f"[listener] toda {etype} ch={ch} -> chiaki-intake (即時)", flush=True)
                _run_intake()
        except Exception as e:
            print(f"[listener] handler error: {e}", flush=True)

    client.socket_mode_request_listeners.append(handle)
    client.connect()
    _beat()
    threading.Thread(target=_watchdog, daemon=True).start()
    print("[listener] connected (Socket Mode: apply-ruling裁定/完了 ＋ chiaki-intake即時)", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
