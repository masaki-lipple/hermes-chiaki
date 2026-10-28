#!/usr/bin/env python3
"""GPTモデルの自動解決（2026-10-28 実障害: ChatGPTアカウントの提供モデルが入れ替わり、固定していた
gpt-5.5が消えて9/30から約4週間Haiku代替のまま運転・通知は誤って「認証期限切れ」と推測していた）のテスト。
①優先リスト→最新版の選択 ②1日キャッシュと強制再解決 ③Unknown model時の再解決＋1回再試行
④発言末尾の表記 ⑤通知の理由分類 ⑥self-healthのGPT全滅検知。このテストは本物のlib.llmを使う。"""
import os
import sys
import types
from pathlib import Path

SCRATCH = Path(__file__).parent / "state_gr"
import shutil; shutil.rmtree(SCRATCH, ignore_errors=True)  # 冪等性=前回の状態を残さない
(SCRATCH / "state").mkdir(parents=True, exist_ok=True)
REPO = "/Users/malus_bot/Claude/Hermes"
os.environ["HERMES_PROFILE_DIR"] = str(SCRATCH)
os.environ["HERMES_LIB"] = REPO
sys.path.insert(0, REPO)

from lib import llm, runtime, source  # noqa: E402

ok = 0
def check(name, cond):
    global ok
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        sys.exit(1)
    ok += 1

AVAIL = ["openai-codex/gpt-6.1-sol", "openai-codex/gpt-6.1-terra", "openai-codex/gpt-6-sol",
         "openai-codex/gpt-5.6-sol", "openai-codex/gpt-5.4-mini"]

# ── ① 選択ロジック ──
check("① first preference available", llm._pick_gpt(AVAIL) == "openai-codex/gpt-6.1-sol")
check("① falls to next preference", llm._pick_gpt(AVAIL[1:]) == "openai-codex/gpt-6.1-terra")
check("① unknown future model -> newest (no mini/nano)",
      llm._pick_gpt(["openai-codex/gpt-7-sol", "openai-codex/gpt-7.2-mini",
                     "openai-codex/gpt-5.4"]) == "openai-codex/gpt-7-sol")
check("① nothing available -> empty", llm._pick_gpt([]) == "")

# ── ② キャッシュ・強制再解決 ──
calls = {"n": 0}
def avail_v1():
    calls["n"] += 1
    return list(AVAIL)
llm._available_gpt_models = avail_v1
check("② resolves and caches", llm._resolve_gpt() == "openai-codex/gpt-6.1-sol" and calls["n"] == 1
      and runtime.load_json("gpt_model.json", {}).get("model") == "openai-codex/gpt-6.1-sol")
llm._resolve_gpt()
check("② cached within TTL (no re-listing)", calls["n"] == 1)
llm._available_gpt_models = lambda: AVAIL[1:]  # 6.1-solが一覧から消えた
check("② force re-resolves", llm._resolve_gpt(force=True) == "openai-codex/gpt-6.1-terra")
llm._available_gpt_models = lambda: []  # 一覧取得に失敗
check("② listing failure keeps cached model", llm._resolve_gpt(force=True) == "openai-codex/gpt-6.1-terra")

# ── ③ Unknown model → 再解決して1回だけ再試行 ──
runtime.save_json("gpt_model.json", {"model": "openai-codex/gpt-5.5", "at": runtime.now_ts()})
llm._available_gpt_models = lambda: list(AVAIL)
ran = []
class P:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err
def fake_run(cmd, capture_output=True, text=True, timeout=90):
    model = cmd[cmd.index("-m") + 1]
    ran.append(model)
    if model == "openai-codex/gpt-5.5":
        return P(1, err="Error: 'Unknown model: openai-codex/gpt-5.5'")
    return P(0, out="応答です")
llm.subprocess.run = fake_run
out = llm._gpt_raw("こんにちは", "sys", 30)
check("③ unknown model -> re-resolve + retry", out == "応答です"
      and ran == ["openai-codex/gpt-5.5", "openai-codex/gpt-6.1-sol"])
check("③ cache updated to working model",
      runtime.load_json("gpt_model.json", {}).get("model") == "openai-codex/gpt-6.1-sol")

# ── ④ 表記 ──
check("④ label from resolved model", llm._label_of("openai-codex/gpt-6.1-sol") == "GPT 6.1"
      and llm._label_of("openai-codex/gpt-6-astra") == "GPT 6" and llm._gpt_label() == "GPT 6.1")
out = llm.gpt("やあ")
check("④ gpt() marks resolved label", out == "応答です" and llm.last_used() == "GPT 6.1")

# ── ⑤ 通知の理由分類（推測でなく実エラーから） ──
r = llm._fallback_reason("gpt rc=1: Error: 'Unknown model: openai-codex/gpt-5.5'")
check("⑤ unknown model reason", "提供一覧から消えて" in r and "認証" not in r)
check("⑤ auth reason", "codex login" in llm._fallback_reason("HTTP 401 Unauthorized"))
check("⑤ other reason shows raw error", "timeout after 90s" in llm._fallback_reason("timeout after 90s"))
sent = []
source.post_message = lambda ch, text: sent.append(text) or {"ok": True, "ts": "1.0"}
llm._note_gpt_fallback("Error: 'Unknown model: openai-codex/gpt-5.5'")
check("⑤ notice pings toda with real reason", len(sent) == 1
      and sent[0].startswith(f"<@{runtime.TODA}>") and "提供一覧から消えて" in sent[0])

# ── ⑥ self-health: GPT全滅の検知 ──
H = f"{REPO}/profile/skills/lipple/self-health/scripts/run.py"
gh = {"__file__": H, "__name__": "health_mod"}
exec(compile(open(H).read(), H, "exec"), gh)
(SCRATCH / "state" / "llm_usage.jsonl").unlink(missing_ok=True)
now = runtime.now_ts()
for i in range(4):
    runtime.append_jsonl("llm_usage.jsonl", {"ts": now - i * 60, "caller": "x", "fn": "gpt",
                                             "model": "GPT 5.5", "ok": False,
                                             "note": "RuntimeError: Unknown model: openai-codex/gpt-5.5"})
    runtime.append_jsonl("llm_usage.jsonl", {"ts": now - i * 60, "caller": "x", "fn": "haiku",
                                             "model": "Haiku 4.5", "ok": True, "note": "代替"})
w = gh["_llm_dead"](now)
check("⑥ gpt all-fail warned (haiku fallback ok)", len(w) == 1 and "GPT経路" in w[0]
      and "Unknown model" in w[0])
runtime.append_jsonl("llm_usage.jsonl", {"ts": now, "caller": "x", "fn": "gpt", "model": "GPT 6.1", "ok": True})
check("⑥ recovered -> no warn", gh["_llm_dead"](now) == [])

print(f"\n{ok} checks passed")
