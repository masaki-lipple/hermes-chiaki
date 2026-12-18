#!/usr/bin/env python3
"""丁寧なGO・送信アプリの署名・listenerのゾンビ接続（2026-12-16 戸田「これなんでうまくいかない？」）のテスト。
実例: 「GOでお願いします。 *Sent using* Grok Build」がGOと認識されず会話扱い→「不具合の話ですか？」と誤応答。
同時に、12/7の再起動後listenerが9日間イベント0件（プロセスは生存）で即時応答が全滅していた。"""
import json
import os
import sys
import types
from pathlib import Path

SCRATCH = Path(__file__).parent / "state_pg"
import shutil; shutil.rmtree(SCRATCH, ignore_errors=True)  # 冪等性=前回の状態を残さない
(SCRATCH / "state").mkdir(parents=True, exist_ok=True)
REPO = "/Users/malus_bot/Claude/Hermes"
os.environ["HERMES_PROFILE_DIR"] = str(SCRATCH)
os.environ["HERMES_LIB"] = REPO
sys.path.insert(0, REPO)

fake_llm = types.ModuleType("lib.llm")
fake_llm.gpt = lambda *a, **k: ""
fake_llm.haiku = lambda *a, **k: ""
fake_llm.reset_used = lambda: None
fake_llm.last_used = lambda: ""
sys.modules["lib.llm"] = fake_llm

from lib import ledger, runtime, source  # noqa: E402

ok = 0
def check(name, cond):
    global ok
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        sys.exit(1)
    ok += 1

now = runtime.now_ts()
MGMT = runtime.CH_CHIAKI_MGMT
REAL_GO = "<@U0BCCMPKD54>\nGOでお願いします。 *Sent using* Grok Build"
REAL_Q = "<@U0BCCMPKD54>\nこれはGOっていったら指摘しに行くんじゃないの？"

# ── runtime: 署名除去と裁定の核 ──
check("signature stripped", runtime.strip_client_signature("GOでお願いします。 *Sent using* Grok Build")
      == "GOでお願いします。")
check("iPhone signature stripped", runtime.strip_client_signature("OKです\niPhoneから送信") == "OKです")
check("core of real GO", runtime.ruling_core(REAL_GO) == "go")
check("core of polite forms", runtime.ruling_core("OKです！") == "ok"
      and runtime.ruling_core("却下でお願いします") == "却下"
      and runtime.ruling_core("了解です") == "了解")
check("question is not GO", runtime.ruling_core("GOでいいですか？") not in runtime.RULING_GO)
check("edit instruction keeps its words", runtime.ruling_core("一文足してでお願いします") == "一文足して")

# ── apply-ruling: 判定 ──
A = f"{REPO}/profile/skills/lipple/apply-ruling/scripts/run.py"
ga = {"__file__": A, "__name__": "apply_mod"}
exec(compile(open(A).read(), A, "exec"), ga)
C = ga["_classify"]
check("apply: real GO -> go", C(REAL_GO.replace("<@U0BCCMPKD54>\n", ""))[0] == "go")
check("apply: 了解です -> go", C("了解です")[0] == "go")
check("apply: 却下でお願いします -> reject", C("却下でお願いします")[0] == "reject")
check("apply: GOでいいですか？ -> skip", C("GOでいいですか？")[0] == "skip")
check("apply: edit instruction stays interpret", C("最後に一文足して")[0] == "interpret")
check("apply: bare GO unchanged", C("GO")[0] == "go" and C("却下")[0] == "reject")

# ── apply-ruling: 12/16の実スレッドの再現（GO→質問の順・GOは署名つき）で実行される ──
posted = []
source.post_thread_reply = lambda ch, ts, text: posted.append((ch, ts, text)) or {"ok": True, "ts": "99.9"}
def fake_read(ch, root):
    if ch == MGMT:
        return [{"ts": "900.0", "user_id": runtime.CHIAKI_SELF, "text": "提案：誤字"},
                {"ts": "901.0", "user_id": runtime.TODA, "text": REAL_GO},
                {"ts": "902.0", "user_id": runtime.CHIAKI_SELF, "text": "これは不具合の話ですか？"},
                {"ts": "903.0", "user_id": runtime.TODA, "text": REAL_Q}]
    return [{"ts": root, "user_id": "U09T44VEZM1", "text": "画像の設定が完了しました、確認お願いいたします1"}]
source.read_thread = fake_read
it = {"status": "pending", "source_channel": "CSRC", "source_ts": "5.0", "finding_kind": "typo",
      "target_user_id": "U09T44VEZM1", "draft": "「いたします1」を「いたします！」に修正お願いします！",
      "verify_found": "いたします1"}
r = ga["_rule_one"]({"items": {"900.0": it}}, "900.0", it)
check("apply: real thread GO executes (question after it is skipped)",
      r == 1 and it["status"] == "awaiting_completion" and posted[0][0] == "CSRC"
      and ledger.entry(f"{MGMT}:901.0").get("status") == "ruled")

# ── intake: 裁定発話としてapplyの領分へ（会話で誤応答しない） ──
R = f"{REPO}/profile/skills/lipple/chiaki-intake/scripts/run.py"
g = {"__file__": R, "__name__": "intake_mod"}
exec(compile(open(R).read(), R, "exec"), g)
check("intake: real GO is a ruling message", g["_is_ruling_message"](REAL_GO))
check("intake: the follow-up question is not", not g["_is_ruling_message"](REAL_Q))
check("intake: polite reject is a ruling message", g["_is_ruling_message"]("<@U0BCCMPKD54> 却下でお願いします"))

# ── listener: 受信ハートビート ──
L = f"{REPO}/profile/skills/lipple/event-listener/scripts/run.py"
src = open(L).read()
block = "_STARTED = " + src.split("_STARTED = ", 1)[1].split("def _watchdog")[0]
ns = {"runtime": runtime, "_time": __import__("time"), "_dt": __import__("datetime"),
      "_logging": __import__("logging"), "os": __import__("os")}
exec(block, ns)
ns["_LAST_EVENT"]["written"] = 0.0
ns["_beat"]()
hb = runtime.load_json("listener_heartbeat.json", {})
check("listener: beat writes heartbeat", float(hb.get("at") or 0) > now - 5)
check("listener: beat is called for every envelope and watchdog started",
      "_beat()  # 何であれ受信した" in src and "threading.Thread(target=_watchdog" in src)
check("listener: watchdog restarts via exit on long silence", "os._exit(1)" in src and "_DEAF_SEC" in src)

# ── self-health: ゾンビ接続の検知 ──
H = f"{REPO}/profile/skills/lipple/self-health/scripts/run.py"
gh = {"__file__": H, "__name__": "health_mod"}
exec(compile(open(H).read(), H, "exec"), gh)
start = gh["_last_workday_9am"](now)
runtime.save_json("listener_heartbeat.json", {"at": start - 9 * 86400})
w = gh["_listener_deaf"](now)
check("self-health: stale heartbeat warned", len(w) == 1 and "受信していない" in w[0])
runtime.save_json("listener_heartbeat.json", {"at": now, "started": start - 86400})
(SCRATCH / "state" / "exec_ledger.jsonl").unlink(missing_ok=True)
for i in range(3):  # 戸田さんの発話が定期走査だけで拾われている（tsは投稿時刻）
    t = start + 3600 + i
    runtime.append_jsonl("exec_ledger.jsonl", {"id": f"C1:{t}", "ts": f"{t:.6f}", "at": t + 300,
                                               "actor": runtime.TODA, "owner": "intake", "status": "handled"})
w = gh["_listener_deaf"](now)
check("self-health: scan-only pickup warned", len(w) == 1 and "0件" in w[0])
t = start + 7200
runtime.append_jsonl("exec_ledger.jsonl", {"id": f"C1:{t}", "ts": f"{t:.6f}", "at": t, "actor": runtime.TODA,
                                           "source": "listener", "owner": "intake", "status": "received"})
check("self-health: listener receiving -> no warn", gh["_listener_deaf"](now) == [])

# 12/17の誤警告の再現: 修正前（listener起動より前）に投稿された発話を、修正後に処理した分は数えない
(SCRATCH / "state" / "exec_ledger.jsonl").unlink(missing_ok=True)
restart_at = start + 3 * 3600
runtime.save_json("listener_heartbeat.json", {"at": now, "started": restart_at})
for i, posted in enumerate((start - 30000, start + 3600)):  # 前日深夜のGO・修正前の質問
    runtime.append_jsonl("exec_ledger.jsonl", {"id": f"C2:{posted}", "ts": f"{posted:.6f}",
                                               "at": restart_at + 600 + i, "actor": runtime.TODA,
                                               "owner": "intake", "status": "handled"})
check("self-health: pre-restart messages not counted (12/17 false alarm)", gh["_listener_deaf"](now) == [])

# 自動再起動が多すぎる日は警告
(SCRATCH / "state" / "listener_restarts.jsonl").unlink(missing_ok=True)
for i in range(10):
    runtime.append_jsonl("listener_restarts.jsonl", {"at": start + 60 * i, "reason": "空回り"})
w = gh["_listener_deaf"](now)
check("self-health: many auto-restarts warned", len(w) == 1 and "10回自動で再起動" in w[0])
(SCRATCH / "state" / "listener_restarts.jsonl").unlink()

# ── listener: 再接続の空回りを検知して再起動（2026-12-18: 毎日04:2x頃から約5秒おきに数千回） ──
storm_src = "_STARTED = " + src.split("_STARTED = ", 1)[1].split("def _watchdog")[0]
exited = []
ns_st = {"runtime": runtime, "_time": __import__("time"), "_dt": __import__("datetime"),
         "_logging": __import__("logging"),
         "os": types.SimpleNamespace(_exit=lambda code: exited.append(code))}
exec(storm_src, ns_st)
clock = [1000.0]
ns_st["_time"] = types.SimpleNamespace(time=lambda: clock[0], sleep=lambda s: None)
for _ in range(5):  # 数時間おきの正常な張り替え＝再起動しない
    clock[0] += 3 * 3600
    ns_st["_note_session"]()
check("listener: normal periodic reconnects do not restart", not exited)
for _ in range(6):  # 5.6秒おきに張り直し＝空回り
    clock[0] += 5.6
    ns_st["_note_session"]()
check("listener: reconnect storm triggers restart", exited and exited[0] == 1)
rs = runtime.read_jsonl("listener_restarts.jsonl")
check("listener: restart reason recorded", rs and "空回り" in rs[-1]["reason"])
import logging as _lg
exited.clear(); ns_st["_SESSIONS"].clear()
hdl = ns_st["_SessionCounter"]()
for _ in range(6):
    clock[0] += 5
    hdl.emit(_lg.LogRecord("slack_sdk.socket_mode", _lg.INFO, "", 0,
                           "A new session has been established (session id: x)", None, None))
check("listener: counts sessions from slack_sdk log records", exited and exited[0] == 1)

# ── listener: Grok Build等アプリ経由の戸田さんの投稿を通す／起動直後は待ってから接続（2026-12-16） ──
acc = "def _accept_event" + src.split("def _accept_event", 1)[1].split("def _mentions_only_others")[0]
ns_acc = {"runtime": runtime}
exec(acc, ns_acc)
passes = ns_acc["_accept_event"]
GROK = {"type": "app_mention", "user": runtime.TODA, "app_id": "A08SKDT6QUW", "channel": "C1", "ts": "1.0",
        "text": REAL_GO}
check("listener: Grok Build mention from toda passes", passes(GROK))
check("listener: toda via app with bot_id still passes", passes({**GROK, "bot_id": "B999"}))
check("listener: other bot is dropped", not passes({**GROK, "user": "U0BOTXXXX", "bot_id": "B999"}))
check("listener: self is dropped", not passes({**GROK, "user": runtime.CHIAKI_SELF}))
check("listener: subtype is dropped", not passes({**GROK, "subtype": "message_changed"}))

settle = "def _settle_after_boot" + src.split("def _settle_after_boot", 1)[1].split("def main")[0]
slept = []
import io as _io
ns3 = {"_time": types.SimpleNamespace(sleep=lambda s: slept.append(s)),
       "open": lambda *a, **k: _io.StringIO("30.5 100.0")}
exec(settle, ns3)
ns3["_settle_after_boot"]()
check("listener: waits after fresh boot", slept and 89 <= slept[0] <= 90)
slept.clear()
ns3["open"] = lambda *a, **k: _io.StringIO("86400.0 100.0")
ns3["_settle_after_boot"]()
check("listener: no wait when booted long ago", not slept)
check("listener: socket-mode reconnect logs go to journal", 'getLogger("slack_sdk.socket_mode")' in src)

print(f"\n{ok} checks passed")
