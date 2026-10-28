"""軽量 LLM ヘルパ（決定論スクリプトから「文面のゆらぎ」だけを Haiku で生成する用）。
標準ライブラリのみ。ANTHROPIC_API_KEY は launcher が profile .env からロード。
判断は呼ばない——短い文面生成だけ。失敗時は呼び側が固定文へフォールバックする前提。
"""
from __future__ import annotations
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

MODEL_HAIKU = "claude-haiku-4-5"
MODEL_OPUS = "claude-opus-4-8"  # 判断系（同期時のルール分類など低頻度）
# 中枢（会話・振り分け）用＝ChatGPT サブスク経由の GPT（非公式 llm-openai-via-codex・追加課金なし）。
# 2026-07-02 アカウント切替(m-toda@null.inc・Plus)で gpt-5.5 が開放された（旧 Team アカウントは 5.4 まで）。
# auth は ~/.codex/auth.json。モデル一覧はアカウント/プランで変わる＝不通時は gpt() が Haiku へ自動退避。
# モデル名は固定しない（2026-10-28 実障害: アカウントの提供モデルが入れ替わり、固定していた
# gpt-5.5が消えて9/30から約4週間Haiku代替のまま運転していた）。優先リストの先頭から「いま提供されて
# いるもの」を自動で選ぶ。リストのどれも無ければ提供一覧の最新版を選ぶ。解決結果は1日キャッシュ。
GPT_PREFS = ("gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-5.6-sol")
GPT_PROVIDER = "openai-codex"
MODEL_GPT = f"{GPT_PROVIDER}/{GPT_PREFS[0]}"  # 解決前の既定（互換用）
GPT_LABEL = "GPT 6.1"  # 発言末尾のモデル表記用（実際の値は _gpt_label() が解決結果から作る）
_GPT_CACHE = "gpt_model.json"
_GPT_TTL = 24 * 3600


def _label_of(model: str) -> str:
    """openai-codex/gpt-6.1-sol → 「GPT 6.1」（発言末尾の表記・従来の「GPT 5.5」形式を維持）。"""
    import re as _re
    m = _re.search(r"gpt-(\d+(?:\.\d+)?)", model or "")
    return f"GPT {m.group(1)}" if m else "GPT"


def _available_gpt_models() -> list:
    """llm CLI に登録されている openai-codex/* のモデル名（失敗時は空）。"""
    try:
        p = subprocess.run([_llm_bin(), "models"], capture_output=True, text=True, timeout=60)
        out = []
        for line in (p.stdout or "").splitlines():
            line = line.strip()
            if f": {GPT_PROVIDER}/" in line:
                out.append(line.split(": ", 1)[1].split()[0])
        return out
    except Exception:
        return []


def _pick_gpt(available: list) -> str:
    for name in GPT_PREFS:
        if f"{GPT_PROVIDER}/{name}" in available:
            return f"{GPT_PROVIDER}/{name}"
    import re as _re

    def _ver(m):  # 優先リストに無い新モデル＝最新版を選ぶ（例: gpt-7-sol が出たら自動で追従）
        v = _re.search(r"gpt-(\d+)(?:\.(\d+))?", m)
        return (int(v.group(1)), int(v.group(2) or 0)) if v else (0, 0)
    cands = [m for m in available if "-mini" not in m and "-nano" not in m and "spark" not in m]
    return max(cands, key=_ver) if cands else ""


def _resolve_gpt(force: bool = False) -> str:
    """いま使うGPTモデル名。キャッシュ（1日）→ 提供一覧から再解決 → 解決不能なら優先リストの先頭。"""
    try:
        from lib import runtime
        st = runtime.load_json(_GPT_CACHE, {})
        if not force and st.get("model") and time.time() - float(st.get("at") or 0) < _GPT_TTL:
            return st["model"]
        picked = _pick_gpt(_available_gpt_models())
        if picked:
            if picked != st.get("model"):
                print(f"[llm] GPTモデルを解決: {st.get('model') or '(なし)'} -> {picked}")
            runtime.save_json(_GPT_CACHE, {"model": picked, "at": time.time()})
            return picked
        return st.get("model") or MODEL_GPT
    except Exception:
        return MODEL_GPT


def _gpt_label() -> str:
    return _label_of(_resolve_gpt())

# 「この処理で実際に使ったモデル」の記録（発言末尾の（GPT 5.4）表記用・戸田要望 2026-07-02）。
# listener はワーカー並列なので threading.local。各ハンドラの処理前に reset_used() すること。
import threading as _threading  # noqa: E402
_last_used = _threading.local()


def reset_used() -> None:
    _last_used.model = ""


def last_used() -> str:
    """直近の呼び出しで実際に文面/判断を作ったモデルの表示名（未使用なら空）。"""
    return getattr(_last_used, "model", "")


def _mark(model_label: str) -> None:
    _last_used.model = model_label


def _caller() -> str:
    """呼び出し元スキル名（R5コスト計測・2026-07-24）。実体は runtime.caller_skill（出口台帳と共用）。"""
    try:
        from lib import runtime
        return runtime.caller_skill()
    except Exception:
        return "unknown"


def _track(fn: str, model: str, t0: float, ok: bool, n_in: int, n_out: int, note: str = "") -> None:
    """LLM呼び出しの計測（R5コスト計測＝Issue「4. R5 コスト計測」・2026-07-24 戸田GO）。
    llm_usage.jsonl に1呼び出し1行。集計・可視化は skills/lipple/llm-usage。
    計測の失敗で本処理（文面生成・判断）は絶対に止めない。"""
    try:
        from lib import runtime
        runtime.append_jsonl("llm_usage.jsonl", {
            "ts": runtime.now_ts(), "caller": _caller(), "fn": fn, "model": model, "ok": ok,
            "ms": int((time.time() - t0) * 1000), "in": n_in, "out": n_out,
            **({"note": note} if note else {})})
    except Exception:
        pass

# chiaki のトンマナ（SOUL のトンマナ規約に対応。戸田さんの調整時はここと SOUL を更新）
CHIAKI_TONE = (
    "あなたは株式会社Lippleのタスク管理担当『Chiaki AI』。社内Slack向けの短い日本語メッセージを書く。"
    "規約: 絵文字なし。簡潔に短く。冗長な丁寧表現（〜いただけますでしょうか/恐れ入りますが等）は避け、"
    "時々はっきり言い切る（例『進捗報告お願いします！』）。あいさつは基本省いて用件から入る。"
    "付ける場合は必ずひらがな——『おはようございます！』は朝(9〜10時台)のみ、『おつかれさま』も可。"
    "『お疲れ様』『お早う』など漢字のあいさつは使わない。です・ます基調・煽らない・温かく。"
    "毎回すこし言い回しを変える（ゆらぎ）。出力は本文のみ。前置き・引用符・宛名(@)は付けない。1〜2文・短め。"
)

_STYLE_CACHE = None  # None=未ロード / ""=無し（毎プロセス1回だけ読む）


def _load_style() -> str:
    """Style_Hermes Agent_総論 を焼いた style_hermes.md（無ければ空）。env→profile state→repo fixtures。"""
    global _STYLE_CACHE
    if _STYLE_CACHE is not None:
        return _STYLE_CACHE
    cands = []
    if os.environ.get("HERMES_STYLE"):
        cands.append(Path(os.environ["HERMES_STYLE"]))
    if os.environ.get("HERMES_PROFILE_DIR"):
        cands.append(Path(os.environ["HERMES_PROFILE_DIR"]) / "state" / "style_hermes.md")
    root = Path(__file__).resolve().parents[1]
    cands += [root / "profile" / "state" / "style_hermes.md",
              root / "fixtures" / "notion" / "style_hermes.md"]
    _STYLE_CACHE = ""
    for c in cands:
        try:
            if c.exists():
                _STYLE_CACHE = c.read_text(encoding="utf-8").strip()
                break
        except Exception:
            pass
    return _STYLE_CACHE


def _chiaki_system() -> str:
    style = _load_style()
    return CHIAKI_TONE + ("\n\n# スタイル(prose)\n" + style if style else "")


def _call(model: str, user: str, system: str, max_tokens: int, timeout: int = 30) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    # 大きな system（スタイル焼き込み時）はプロンプトキャッシュで安く繰り返す
    sys_field = ([{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
                 if len(system) >= 4000 else system)
    body = {"model": model, "max_tokens": max_tokens, "system": sys_field,
            "messages": [{"role": "user", "content": user}]}
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as e:
        # エラー本文を例外へ含める（2026-08-06 実障害: クレジット残高切れの400が「Bad Request」と
        # しか記録されず、原因特定まで3日ぶん盲目だった。本文には credit balance 等の理由が入っている）
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            detail = ""
        raise RuntimeError(f"anthropic HTTP {e.code}: {detail}") from None
    parts = [b.get("text", "") for b in res.get("content", []) if b.get("type") == "text"]
    return "".join(parts).strip()


def haiku(user: str, system: str | None = None, max_tokens: int = 150) -> str:
    """短い文面生成（既定 system＝CHIAKI_TONE＋焼いたスタイル）。判断は呼ばない。"""
    sys_prompt = system if system is not None else _chiaki_system()
    t0 = time.time()
    try:
        out = _call(MODEL_HAIKU, user, sys_prompt, max_tokens)
    except Exception as e:
        _track("haiku", "Haiku 4.5", t0, False, len(user) + len(sys_prompt), 0, f"{type(e).__name__}: {e}"[:150])
        raise
    _mark("Haiku 4.5")
    _track("haiku", "Haiku 4.5", t0, True, len(user) + len(sys_prompt), len(out))
    return out


def opus(user: str, system: str = "", max_tokens: int = 1024) -> str:
    """判断系（同期時のレギュレーション分類など低頻度）。強モデルで信頼性重視。"""
    sys_prompt = system or "あなたは正確な日本語校正・分類アシスタントです。指示に厳密に従う。"
    t0 = time.time()
    try:
        out = _call(MODEL_OPUS, user, sys_prompt, max_tokens, timeout=90)
    except Exception as e:
        _track("opus", "Opus 4.8", t0, False, len(user) + len(sys_prompt), 0, f"{type(e).__name__}: {e}"[:150])
        raise
    _mark("Opus 4.8")
    _track("opus", "Opus 4.8", t0, True, len(user) + len(sys_prompt), len(out))
    return out


def _llm_bin() -> str:
    """`llm` CLI の場所（systemd/cron の PATH に ~/.local/bin が無くても解決）。"""
    return (os.environ.get("HERMES_LLM_BIN")
            or shutil.which("llm")
            or str(Path.home() / ".local/bin/llm"))


def _gpt_raw(user: str, system: str, timeout: int) -> str:
    def _run(model: str):
        cmd = [_llm_bin(), "-m", model, user]
        if system:
            cmd += ["-s", system]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    model = _resolve_gpt()
    p = _run(model)
    if p.returncode != 0 and "Unknown model" in (p.stderr or ""):
        # 提供一覧からモデルが消えた＝キャッシュを捨てて再解決し、別モデルなら1回だけ再試行
        alt = _resolve_gpt(force=True)
        if alt != model:
            p = _run(alt)
    if p.returncode != 0:
        raise RuntimeError(f"gpt rc={p.returncode}: {(p.stderr or '').strip()[:200]}")
    return (p.stdout or "").strip()


def _fallback_reason(err: str) -> str:
    """GPT経路の失敗理由を、推測ではなく実際のエラーから分類して書く（2026-10-28: 旧文面は常に
    「認証期限切れの可能性」と書いていたが、実際の原因はモデル名の消滅だった）。"""
    e = err or ""
    if "Unknown model" in e:
        return ("使用中のモデルがChatGPTアカウントの提供一覧から消えており、自動での切り替えにも"
                "失敗しました。lib/llm.pyのGPT_PREFSの見直しが必要です。")
    if any(k in e.lower() for k in ("401", "unauthorized", "login", "token", "auth")):
        return "認証（codex login）の期限切れが原因のようです。VPSで再ログインが必要です。"
    if any(k in e.lower() for k in ("429", "rate limit", "usage limit")):
        return "ChatGPTプランの利用上限に達しているようです。時間をおいて自動で戻ります。"
    return f"エラーの内容: {e[:120]}"


def _note_gpt_fallback(err: str) -> None:
    """GPT 経路が落ちたら日1回だけ #8902 に控え（サイレント劣化にしない・handoff_C の故障検知方針）。"""
    try:
        import datetime as _dt
        from lib import runtime, source
        today = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))).strftime("%Y-%m-%d")
        st = runtime.load_json("gpt_fallback_notice.json", {})
        if st.get("date") == today:
            return
        runtime.save_json("gpt_fallback_notice.json", {"date": today, "err": err[:200]})
        source.post_message(runtime.CH_CHIAKI_MGMT,
                            f"<@{runtime.TODA}>\n報告：GPTルートの不調\n\n"
                            "ChatGPTサブスク経由のGPT呼び出しが失敗したため、本日はHaikuで代替しています。"
                            + _fallback_reason(err))
    except Exception:
        pass


def gpt(user: str, system: str | None = None, max_tokens: int = 450, timeout: int = 90) -> str:
    """中枢（会話・振り分け）用。ChatGPT サブスク経由の GPT（モデルは _resolve_gpt が自動解決）を叩き、失敗時は Haiku へ自動フォールバック
    （高額側でなく安価側への退避＝コスト方針と整合）＋日1回 #8902 に控え。呼び側の扱いは haiku() と同じ。"""
    sys_prompt = system if system is not None else _chiaki_system()
    t0 = time.time()
    try:
        out = _gpt_raw(user, sys_prompt, timeout)
        if out:
            label = _gpt_label()
            _mark(label)
            _track("gpt", label, t0, True, len(user) + len(sys_prompt), len(out))
            return out
        raise RuntimeError("gpt empty response")
    except Exception as e:
        print(f"[llm] gpt failed -> haiku fallback: {type(e).__name__}: {e}")
        _track("gpt", _gpt_label(), t0, False, len(user) + len(sys_prompt), 0,
               f"{type(e).__name__}: {e}"[:150])
        _note_gpt_fallback(str(e))
        t1 = time.time()
        out = _call(MODEL_HAIKU, user, sys_prompt, max_tokens)
        _mark("Haiku 4.5・代替")  # GPT不通の退避＝表記で見分けられるように
        _track("haiku", "Haiku 4.5", t1, True, len(user) + len(sys_prompt), len(out), "代替")
        return out
