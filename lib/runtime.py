"""プロファイル状態の読み書き・パス解決・findings/proposal 補助。

state/*.json は本番(box)で skill scripts が読み書きする運用状態。
時刻は実時間でよい（cron 実行）。Workflow スクリプトではないので Date 制限なし。
"""
from __future__ import annotations
import json
import os
import re
import time
from pathlib import Path

# profile dir: env 優先（box: ~/.hermes/profiles/management）、無ければリポジトリの profile/
PROFILE_DIR = Path(os.environ.get("HERMES_PROFILE_DIR")
                   or Path(__file__).resolve().parents[1] / "profile")
STATE_DIR = PROFILE_DIR / "state"

# 監視/発信チャンネル
CH_YU_PDCA = "C09U4T1BBU0"
CH_NICHIJI = "C045C1ZBX26"
CH_CHIAKI_PDCA = "C0BC6PPG013"
CH_CHIAKI_MGMT = "C0BCE19BN2G"
TODA = "U9R35H06L"
GCP_TASK_BOT = "U0BBZ3B3UNS"
CHIAKI_SELF = "U0BCCMPKD54"  # 新Bot「Chiaki AI」の user_id。処理・独り言はこれでセルフメンション


def now_ts() -> float:
    return time.time()


# 日本の祝日（内閣府暦・静的定数）。※毎年12月に翌々年分を追記すること（欠けても実害は
# 「祝日に平日どおり動く＝従来挙動」のみ。誤登録すると平日に1日沈黙するので公式暦から転記）。
JP_HOLIDAYS = frozenset({
    # 2026
    "2026-01-01", "2026-01-12", "2026-02-11", "2026-02-23", "2026-03-20",
    "2026-04-29", "2026-05-03", "2026-05-04", "2026-05-05", "2026-05-06",
    "2026-07-20", "2026-08-11", "2026-09-21", "2026-09-22", "2026-09-23",
    "2026-10-12", "2026-11-03", "2026-11-23",
    # 2027
    "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-21",
    "2027-03-22", "2027-04-29", "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-07-19", "2027-08-11", "2027-09-20", "2027-09-23",
    "2027-10-11", "2027-11-03", "2027-11-23",
})


def is_jp_workday(ts: float | None = None) -> bool:
    """JSTで土日でも祝日でもない日か（cron は平日刻みだが祝日を知らないため、スキル側で弾く用）。"""
    import datetime as _dt
    jst = _dt.datetime.fromtimestamp(ts if ts is not None else now_ts(),
                                     _dt.timezone(_dt.timedelta(hours=9)))
    return jst.weekday() < 5 and jst.strftime("%Y-%m-%d") not in JP_HOLIDAYS


def _path(name: str) -> Path:
    return STATE_DIR / name


def load_json(name: str, default=None):
    p = _path(name)
    if not p.exists():
        return default if default is not None else {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default if default is not None else {}


def save_json(name: str, data) -> None:
    # temp に書いて os.replace で原子的に置換（同一FS）。並行読み手の部分読み取り(JSONDecodeError→空default)を根絶。
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = _path(name)
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


APPROVALS_LOCK = "/tmp/chiaki_apply.lock"  # 裁定台帳の書き手全員が共有（apply-rulingのcron/listenerと同一）
INTAKE_ITEMS_LOCK = "/tmp/chiaki_intake_items.lock"  # chiaki_intake.json の書き手（intake/codex-runner）が共有


def caller_skill() -> str:
    """呼び出し元スキル名（スタックから skills/lipple/<name>/ を探す）。R5計測とR6出口台帳で共用。"""
    try:
        import inspect
        from pathlib import Path as _P
        for fr in inspect.stack()[2:]:
            parts = _P(fr.filename).parts
            if "skills" in parts:
                i = parts.index("skills")
                if len(parts) > i + 2:
                    return parts[i + 2] if parts[i + 1] == "lipple" else parts[i + 1]
        import sys as _sys
        return _P(_sys.argv[0]).stem or "unknown"
    except Exception:
        return "unknown"


def intake_lock():
    """chiaki_intake.json の読み書き排他（2026-07-23 監査レビュー確定バグ: intakeがLLM待ちの間に
    codex-runnerのpropose引き継ぎが挿入したawaiting_confirmを、intakeの古いコピーの丸ごと上書きが
    消していた＝確認ターンのlost update・承認済みIssueの無音消失）。書き手はこのロック下で
    読み直し→マージ→保存する。"""
    import fcntl
    from contextlib import contextmanager

    @contextmanager
    def _lock():
        with open(INTAKE_ITEMS_LOCK, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    return _lock()


def approvals_lock():
    """pending_approvals.json の読み書き排他（再設計R3）。書き手3系統（apply-ruling/intakeの
    retract/propose-to-approval）が別ロックで load→modify→save し、状態遷移が競合で消え得た
    （2026-07-14 レビュー確定バグ）。apply-ruling は cron の flock / listener の flock で
    実行全体がこのロック下＝他の書き手が短くこれを取れば全書き込みが直列化される。"""
    import fcntl
    from contextlib import contextmanager

    @contextmanager
    def _lock():
        with open(APPROVALS_LOCK, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    return _lock()


def append_jsonl(name: str, row: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(_path(name), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(name: str) -> list[dict]:
    p = _path(name)
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue  # 部分書込みの破損1行でキュー全体を殺さない（load_jsonと同じ寛容方針）
    return out


def load_policy() -> dict:
    return load_json("policy.json", {
        "quality_nudges_require_approval": True,
        "stall_nudge_wording_require_approval": True,
        "notion_writes_require_approval": True,
    })


def record_finding(kind: str, payload: dict) -> None:
    """承認が要る判断候補を findings キューに積む（propose-to-approval が #8902 へ出す）。"""
    append_jsonl("findings.jsonl", {"ts": now_ts(), "kind": kind, "status": "new", **payload})


def load_tuning(skill: str, n: int = 6) -> list:
    """既存 tuning.json（旧 soft 学習の凍結データ）。新規調整は chiaki-intake が Rule Registry へ起票（自動蓄積は廃止）。
    指定 skill＋general の直近 n 件を返す。各生成（silence/pdca/propose）が文面に反映する。"""
    t = load_json("tuning.json", {})
    items = list(t.get(skill, [])) + list(t.get("general", []))
    return [d.get("directive", d) if isinstance(d, dict) else d for d in items][-n:]


_PUNCT_END = "。！？!?、，…「」『』（）()：:〜・"
_MODEL_TAG = re.compile(r"[（(][ 　]*(?:GPT|Haiku|Opus)(?:[ 　]*[0-9.]+)?(?:・代替)?[ 　]*[）)]")
_MODEL_TAG_TAIL = re.compile(rf"[ \t　]*{_MODEL_TAG.pattern}[ \t　]*$")
_URL_LINE = re.compile(r"^<?https?://")


# 送信アプリが本文末尾に自動で付ける署名（2026-12-16 実例:「GOでお願いします。 *Sent using* Grok Build」が
# 裁定語と認識されず、GOが会話扱いになった）。末尾にあるものだけ外す＝本文中の言及は残す。
_CLIENT_SIG_RE = re.compile(
    r"[\s　]*(?:\*?\s*Sent\s+(?:using|from|via)\s*\*?[^\n]*|(?:iPhone|Android|iPad)から送信)[\s　]*$",
    re.I)
# 裁定語の後ろに付く丁寧な言い回し（長い順＝食べ残し防止）
_POLITE_TAILS = ("でお願いします", "でおねがいします", "でお願いいたします", "でお願い", "お願いします",
                 "おねがいします", "お願いいたします", "で大丈夫です", "で大丈夫", "でokです", "でok",
                 "でいいです", "でいいよ", "でいい", "でしたら", "です", "で")


# 裁定語の正本（apply-ruling・intake・listenerが共有＝経路で判定がずれない）
RULING_GO = frozenset({"go", "ok", "おk", "おけ", "ｏｋ", "ゴー", "承認", "いいね", "了解", "りょうかい", "よし"})
RULING_REJECT = frozenset({"却下", "却下で", "却下します", "ng", "見送り", "見送る", "見送ります", "見送りで",
                           "ボツ", "ボツで", "なしで", "不要", "スルー", "スルーで", "やめて", "流して"})


def strip_client_signature(text: str) -> str:
    prev = None
    t = text or ""
    while prev != t:
        prev, t = t, _CLIENT_SIG_RE.sub("", t)
    return t


def ruling_core(text: str) -> str:
    """裁定判定用の正規化: メンション・送信アプリの署名・空白・句読点・記号を除いて小文字化し、
    末尾の丁寧な言い回し（でお願いします等）を1つ外した「核」を返す。apply-ruling・intake・listenerの
    判定はすべてこれを通す＝経路によって「GOかどうか」の結論が変わらない（2026-12-16）。"""
    z2h = str.maketrans("ＧＯＫＮ０１２３４５６７８９", "GOKN0123456789")
    t = re.sub(r"<@U[A-Z0-9]+>", "", strip_client_signature(text or "")).translate(z2h).lower()
    core = re.sub(r"[\s　。、!！.．…~〜?？*＊_ｗw笑👍🙆\U0001F300-\U0001FAFF]+", "", t)
    for tail in _POLITE_TAILS:
        if core.endswith(tail) and len(core) > len(tail):
            return core[:-len(tail)]
    return core


def ensure_punct(text: str) -> str:
    """各文末に句読点「。」を確実に付ける（メンション/チャンネル単独行・コードブロック内・空行は除外）。"""
    out, in_code = [], False
    for ln in (text or "").split("\n"):
        s = ln.rstrip()
        t2 = s.strip()
        if t2.startswith("```"):
            in_code = not in_code
            out.append(s)
            continue
        if in_code or not t2:
            out.append(s)
            continue
        if (t2.startswith("<@") or t2.startswith("<!")) and t2.endswith(">") and " " not in t2:
            out.append(s)  # メンション/チャンネル単独行
            continue
        if "://" in t2:
            out.append(s)  # URL 行
            continue
        if set(t2) <= set("ー—–-＝=・　 "):
            out.append(s)  # 区切り行（ーーーーー等）
            continue
        if "：" in t2 and len(t2.split("：", 1)[0]) <= 8:
            out.append(s)  # 短いラベル行（提案：/対象：/検知：等）は文末扱いしない
            continue
        if s[-1] not in _PUNCT_END:
            s = s + "。"
        out.append(s)
    return "\n".join(out)


def _strip_model_tag_tail(text: str) -> str:
    """末尾の手書き/既存モデル表記を除く。本文中の通常の括弧表現は触らない。"""
    s = (text or "").rstrip()
    while True:
        ns = _MODEL_TAG_TAIL.sub("", s).rstrip()
        if ns == s:
            return s
        s = ns


_MODEL_TAG_ONLY = re.compile(rf"^{_MODEL_TAG.pattern}$")


def append_model_tag(text: str, tag: str) -> str:
    """LLM使用モデル表記を1つだけ付ける（2026-07-21 戸田最終指定:
    「テキストのときは改行なし、URLが最後のときは改行あり」）。

    - テキストで終わる投稿 → 最後の本文行の文末に続けて付ける（改行なし）。
    - URL行で終わる投稿 → 末尾に独立行で付ける（本文の途中に食い込ませない）。
    二重付与の防止: 末尾のタグ単独行と、最後の本文行の行末に紛れ込んだタグは剥がしてから付け直す。
    """
    tag = (tag or "").strip()
    if not tag:
        return text
    suffix = f"（{tag}）"
    lines = (text or "").rstrip().split("\n")
    cleaned: list[str] = []
    seen_text = False
    for ln in reversed(lines):
        s = ln.strip()
        if not seen_text and s:
            if _MODEL_TAG_ONLY.match(s):
                continue  # 末尾側のタグ単独行は捨てて付け直す
            if not _URL_LINE.match(s):
                ln = _strip_model_tag_tail(ln)  # 最後の本文行の行末タグを剥がす
                if ln.strip() and ln.rstrip()[-1] not in _PUNCT_END:
                    ln = ln.rstrip() + "。"
                seen_text = True
                if not ln.strip():
                    continue
        cleaned.append(ln)
    base = "\n".join(reversed(cleaned)).rstrip()
    if not base:
        return suffix
    out = base.split("\n")
    if _URL_LINE.match(out[-1].strip()):
        return f"{base}\n{suffix}"  # URL終わり＝独立行（URLを壊さない・本文に食い込ませない）
    out[-1] = out[-1].rstrip() + suffix  # テキスト終わり＝文末に続ける（句読点は上で担保済み）
    return "\n".join(out)
