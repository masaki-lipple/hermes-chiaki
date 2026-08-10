"""会話コア v2（Phase A+B+C・2026-07-10 戸田「根本として会話が自然じゃない」への抜本対応）。

どの入口（intake の初回応対・確認ターン・codex-runner のスレッド対話）でも、同じ文脈パッケージ＝
①スレッド全文（自分の発言を「あなた」と明示） ②このスレッドでの自分の状態・行動の事実
（裁定・起票・Codex作業・出した通知の内容） ③修正報告の知識 ④システム状態（Codex利用上限等）
⑤長期記憶（決定・好み・注意点）＋直近の別スレッドのやりとり（Phase C）
を読んでから、統一されたアクション集合で「返事」と「対応」を一括判断する。

このモジュールは判断のみ＝実行は各スキルの決定論ハンドラ（口はGPT・手は決定論）。
出力不正・LLM不通は None を返し、呼び側が従来ロジックへフォールバックする（無反応にしない）。

Phase C（スレッドを跨ぐ記憶）:
- 会話台帳: decide() の判断が実際に実行へ採用された時だけ、呼び側が commit() で convo_memory.json に
  記録する（採用されずフォールバックした判断は記録しない＝記憶と事実を食い違わせない）。
- 長期記憶: convo-memory（夜間cron）が台帳から「決定・好み・注意点」を短文に蒸留して同ファイルの
  notes に保持。decide() は毎回この2つを注入＝スレッドを跨いでも「さっきの件」「昨日の話」が通じる。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time

from lib import runtime, source

# 人物の固定表記（正本）。Slackの表示名は可変＝表示にはこのマップを最優先で使う
# （2026-07-23 戸田「発話者がゆらいでいる、Masaki Toda、Yu Matsunaga、Risa Nemotoといった表記で固定」）。
NAMES = {"U9R35H06L": "Masaki Toda", "U09T44VEZM1": "Yu Matsunaga", "U9UA8NQCB": "Risa Nemoto",
         runtime.CHIAKI_SELF: "Chiaki AI"}

# 統一アクション集合（説明はそのままプロンプトに載る）
ACTIONS = {
    "propose": "新しい指摘・依頼を起票の確認にかける。proposals に案（type=issue|rule・issue_kind=バグ|変更|新機能|その他・"
               "rule_kind=用語|レギュレーション|スタイル・要約・詳細・routine）。起票は必ず確認後＝この場で登録はしない。"
               "reply で案の中身を自然に示し、「Issueとして処理しますか？」と確認する（2026-07-21 戸田指定の聞き方。"
               "表記は英字の「Issue」＝カタカナで「イシュー」と書かない）。"
               "テスト・運用・コードを良くする改善の話題が出たとき（あなた自身が改善を思いついたときも含む）は、"
               "流さず・勝手に進めず、必ずこのアクションで確認にかける。",
    "file": "提示済みの案の登録を承認された（OK/はい/Issueに追加で 等。他の話が同居していても承認が含まれていれば file）。"
            "reply には登録した旨＋同居していた話への応答（URLはシステムが付ける）。"
            'issueの場合 "codex": true/false。true は戸田さんが実装の開始まで明示したときだけ'
            "（「Codexに回して」「実装して」等）。「イシューに入れておこう」「起票だけ」「いったん」"
            "「あとで」は false＝起票のみが既定（2026-08-07 戸田「イシューに追加するだけでいいのに"
            "Codexまわしはじめた、これ危険すぎる」。最終判定はシステムが実文で行う）。"
            "codex=true のときは「Codexに回す・進捗はこのスレッドに報告する」旨も reply の中で自然に伝える"
            "（システムは文を足さない＝あなたの一文で完結させる）。"
            "返信に新しい指摘が同居していれば proposals に次の案。",
    "revise": "案の内容・振り分けの変更指示（「それRuleね」等）。proposals に修正版の全件。reply で新しい案を示して確認。",
    "cancel": "却下・見送り。",
    "edit_post": "過去の特定の投稿そのものを直す依頼。instruction に直し方を具体的に。"
                 "毎回の定型投稿・自動投稿の形式や仕組みを今後ずっと変える依頼（例: 毎朝の観測開始"
                 "メッセージの並び順・書式の変更）は edit_post ではなく propose（issue=コード変更）にする。",
    "company_rule": "このルールを社内レギュレーション_DB（正本）にも登録する依頼。company に "
                    '{"rule","content","category"(用字・表記|数字・英字|記号・約物|文末・語尾|表現・NG|体裁・構成),"wrong","right"}。',
    "set_main_task": "タスクの親子関係＝メインタスクの設定・付け替えの依頼（「これのメインタスクはこれ」"
                     "「メンタスク設定して」等・2026-08-07 戸田GO）。proposals に1件だけ: "
                     '{"type": "main_task", "要約": "メインタスク設定: <対象>→<メイン>", '
                     '"task_url": "対象タスクのURL（本文にあれば・無ければ空=このスレッドのタスク）", '
                     '"main_url": "メインタスクのNotion URLかSlackスレッドリンク（本文にあれば）", '
                     '"main_hint": "メインタスクの名前"}。'
                     "reply は「＜対象＞のメインタスクを＜メイン＞に設定します。OKですか？」の確認質問"
                     "（この場では設定しない＝実行はOKの後）。",
    "codex_continue": "進行中のCodex作業への追加指示・やり直し。instruction に Codex への指示を具体的に。reply は着手の一言。",
    "deploy_request": "本番反映の依頼（「反映して」等）。反映はClaude Codeのレビュー後＝その旨を reply で自然に。",
    "retract": "あなたの直前のアクション（修正依頼・通知・リマインド等）が誤り・宛先違い・不要と指摘された。"
               "reply で率直に謝り正しい内容を言い直す（システムが該当投稿に取り消し注記を入れ、関連する裁定を閉じる）。",
    "answer": "回答・雑談・承知＝アクションなしの自然な返事。「なぜ？」は修正報告の記録に基づき「こういうバグでした・"
              "こう直しました」と答える。記録に無いことは正直に分からないと言う。"
              "answer は何も実行しない＝「登録します」「Codexに回します」「進捗はこのスレッドに返します」の"
              "ような実行の報告・約束を書かない（起票は propose/file 側の仕事。2026-07-24 週次レビュー: "
              "answer で起票済みかのような返事をして実際には何も登録されていない虚偽が起きた）。",
    "silent": "応答不要（FYI・独り言など、返事がかえって邪魔な場合）。reply は空。",
}

MODES = {
    "initial": ("propose", "edit_post", "retract", "company_rule", "set_main_task", "answer", "silent"),
    "confirm": ("file", "revise", "cancel", "edit_post", "company_rule", "set_main_task", "retract", "answer"),
    "filed": ("propose", "company_rule", "retract", "edit_post", "set_main_task", "answer"),
    "codex_thread": ("codex_continue", "deploy_request", "retract", "company_rule", "answer", "propose"),
}
# codex_thread の propose: 進行中ブランチと別の新しい改善案が出たとき用。runner が確認を出し、
# 以降の「OK」は intake の確認ターンへ引き継がれて起票される（2026-07-21 戸田「イシューとして
# 処理しますか？ってきいてほしい」）。現在の作業の続き・手直しは従来どおり codex_continue。


def display_name(uid: str) -> str:
    return NAMES.get(uid) or source.user_display_name(uid) or "参加者"


# ── 発話ゲート（整合パック11・2026-07-29 戸田「A. 発話と実行の整合 これは全部やろう」） ──
# 実行の主張・約束の文を、当ターンで実際に成立した副作用（effects）と照合し、裏付けの無い文だけを
# 落とす。プロンプト規約（answerで実行報告を書かない等）を決定論で保証する層。
# 実例: 2026-07-23 answerが「Issueに登録しCodexに回します。進捗を返します」と虚偽の実行報告をした。
# effects の語彙: filed(起票URL作成) / queued(codex_queue投入) / edited(chat.update成立) /
#   retracted(取り消し注記成立) / posted(対象スレッドへ投稿) / company_rule(社内DB登録) /
#   retry_scheduled(台帳failedによる自動再試行が実在)
# 未来形（これから実行する約束）は当ターンの実効が必須。過去形（〜しました/済み）は正当な
# 「過去の事実の言明」があり得るため、記録（起票URL・nudge・キュー等）の裏付けでも通す
# （2026-07-29 敵対検証で確定: 初版は「これ登録された？」への正しい回答まで検閲していた）。
_CLAIM_FUTURE = [
    (re.compile(r"(Issue|イシュー)[^。！？\n]{0,10}(登録|起票)します"), "filed"),
    (re.compile(r"Codexに(回します|任せます|実装させます)"), "queued"),
    (re.compile(r"進捗[^。！？\n]{0,10}(スレッド|ここ)[^。！？\n]{0,6}(返します|報告します)"), "queued"),
    (re.compile(r"(あとで|後で|のちほど|改めて|確認して(から)?)[^。！？\n]{0,14}"
                r"(返します|返信します|報告します|連絡します|お知らせします)"), "retry_scheduled"),
]
_CLAIM_PAST = [
    (re.compile(r"(登録|起票)(しました|済み)"), "filed"),
    (re.compile(r"Codexに(回しました|任せました)"), "queued"),
    (re.compile(r"(投稿|送信)しました"), "posted"),
    (re.compile(r"取り消しました"), "retracted"),
    (re.compile(r"社内レギュレーション[^。！？\n]{0,8}(登録|保存)しました"), "company_rule"),
]


def _past_evidence(eff: str, ch: str, root: str) -> bool:
    """過去形の実行主張の裏付けを記録から確認（決定論・スレッドスコープ）。"""
    try:
        if not root:
            return False
        if eff == "filed":
            items = runtime.load_json("chiaki_intake.json", {"items": {}}).get("items", {})
            return any(v.get("thread_root") == root and v.get("page_urls") for v in items.values())
        if eff == "company_rule":
            return any(r.get("event") == "company_rule" and r.get("thread_root") == root
                       for r in runtime.read_jsonl("intake_log.jsonl"))
        if eff == "queued":
            return any(str(q.get("thread")) == root for q in runtime.read_jsonl("codex_queue.jsonl"))
        pend = runtime.load_json("pending_approvals.json", {"items": {}}).get("items", {})
        it = pend.get(root) or next((v for v in pend.values() if v.get("source_ts") == root), None)
        if not it:
            return False
        if eff == "posted":
            return bool(it.get("nudge_ts"))
        if eff == "retracted":
            return it.get("status") == "retracted"
    except Exception:
        return False
    return False


def claims_gate(text: str, effects: set, ch: str = "", root: str = "") -> tuple[str, list[str]]:
    """(残す本文, 落とした文のリスト)。疑問文（？で終わる文＝確認の提案）は対象外。"""
    kept: list[str] = []
    dropped: list[str] = []
    for sent in re.split(r"(?<=[。！!？?\n])", text or ""):
        s = sent.strip()
        if not s or s.endswith(("？", "?")):
            kept.append(sent)
            continue
        bad = next((pat.pattern for pat, eff in _CLAIM_FUTURE
                    if pat.search(s) and eff not in effects), None)
        if not bad:
            bad = next((pat.pattern for pat, eff in _CLAIM_PAST
                        if pat.search(s) and eff not in effects
                        and not _past_evidence(eff, ch, root)), None)
        (dropped if bad else kept).append(sent)
    return "".join(kept).strip(), [d.strip() for d in dropped if d.strip()]


# ── Phase C: スレッドを跨ぐ記憶 ─────────────────────────
MEM_FILE = "convo_memory.json"
LEDGER_CAP = 120   # 会話台帳の保持件数（リングバッファ）
NOTES_CAP = 25     # 長期記憶（決定・好み・注意点）の上限
_last: dict | None = None  # decide() の直近の判断（commit() されるまでの仮置き）

_CH_LABEL = {runtime.CH_CHIAKI_MGMT: "#8902", runtime.CH_CHIAKI_PDCA: "#5902"}


def memory() -> dict:
    return runtime.load_json(MEM_FILE, {"ledger": [], "notes": []})


def commit() -> None:
    """直近の decide() の判断を会話台帳へ記録する。呼ぶのは判断を実行に採用した呼び側だけ＝
    フォールバックに落ちた判断は残らない（台帳は「実際にあった会話」の記録）。"""
    global _last
    if not _last:
        return
    try:
        mem = memory()
        led = mem.setdefault("ledger", [])
        led.append(_last)
        mem["ledger"] = led[-LEDGER_CAP:]
        runtime.save_json(MEM_FILE, mem)
    except Exception:
        pass
    _last = None


def _notes_text(mem: dict) -> str:
    out = []
    for n in (mem.get("notes") or [])[:NOTES_CAP]:
        note = (n.get("note") or "").strip()
        if note:
            kind = n.get("kind") or ""
            out.append(f"- {('[' + kind + '] ') if kind else ''}{note[:120]}")
    return "\n".join(out) or "- （まだ無し）"


def _cross_thread_text(mem: dict, root: str, n: int = 6) -> str:
    """直近の別スレッドでのやりとり（新しい順）。今のスレッドの分は本文で読めるので除外。"""
    out = []
    for e in reversed(mem.get("ledger") or []):
        if e.get("root") == root:
            continue
        ch_label = _CH_LABEL.get(e.get("ch") or "", "")
        act = e.get("action") or ""
        if e.get("gist"):
            act += f"＝{e['gist'][:60]}"
        out.append(f"- [{e.get('dt', '')}{('・' + ch_label) if ch_label else ''}] "
                   f"戸田さん「{(e.get('said') or '')[:80]}」→あなた({act}):"
                   f"「{(e.get('reply') or '')[:80]}」")
        if len(out) >= n:
            break
    return "\n".join(out) or "- （直近の別スレッドの会話なし）"


def fix_reports(n: int = 6) -> str:
    """#8902 の直近の修正報告＝自分がどう直されてきたかの知識源。"""
    try:
        out = []
        # read_recent は古い順＝逆順に走査しないと「最新の修正報告」でなく窓内の最古6件を拾う
        # （2026-07-14 レビュー確定バグ: 直近の修正が知識から欠落し「なぜ？」に古い答えを返す）
        for m in reversed(source.read_recent(runtime.CH_CHIAKI_MGMT, limit=40)):
            t = m.get("text") or ""
            if m.get("user_id") == runtime.CHIAKI_SELF and "報告：" in t[:40]:
                out.append(f"[{(m.get('datetime') or '')[:16]}] {t[:400]}")
            if len(out) >= n:
                break
        return "\n---\n".join(out) or "（まだ無し）"
    except Exception:
        return "（取得失敗）"


def _task_link_facts(*texts: str) -> list[str]:
    """会話に出てくる観測タスク名のスレッドURLを事実として渡す（2026-07-24 週次レビュー#1:
    「該当スレッドのURLちょうだい」にチャンネルURLしか出せなかった＝task_ledgerにch/tsが
    あるのに会話へ未接地だった）。名前の完全部分一致のみ・最大3件＝誤リンクを出さない。"""
    try:
        blob = " ".join(texts)
        out: list[str] = []
        for t in runtime.load_json("task_ledger.json", {}).get("tasks", {}).values():
            name = t.get("task") or ""
            if len(name) >= 4 and name in blob and t.get("channel") and t.get("ts"):
                url = f"https://lipple.slack.com/archives/{t['channel']}/p{t['ts'].replace('.', '')}"
                out.append(f"タスク「{name}」のスレッドURL: {url}（URLを聞かれたらこれを出す）")
            if len(out) >= 3:
                break
        return out
    except Exception:
        return []


def thread_facts(ch: str, root: str) -> list[str]:
    """このスレッドに関する自分の状態・行動の事実（決定論で組み立て＝GPTに推測させない）。
    「自分が何をしたか」を知らないまま辻褄合わせの返答をする問題（松永/松下誤通知の生返事）の根治。"""
    facts: list[str] = []
    if ch and root:
        facts.append(f"このスレッド自身のURL: https://lipple.slack.com/archives/{ch}/p{root.replace('.', '')}")
    try:
        pend = runtime.load_json("pending_approvals.json", {"items": {}}).get("items", {})
        it = pend.get(root)
        if it:  # このスレッド＝裁定（提案）スレッド
            tgt = it.get("target_name") or display_name(it.get("target_user_id") or "")
            facts.append(f"このスレッドはあなたの{it.get('finding_kind', '')}提案。状態={it.get('status')}・"
                         f"対象={tgt}さんの投稿。")
            if it.get("final_text"):
                facts.append(f"あなたが対象スレッドへ出した依頼文:「{it['final_text'][:150]}」")
            # 投稿の実在は時刻・リンク付きで明示する（2026-07-23 実バグ: 投稿済みなのに戸田さんの
            # 「投稿されていないよね？」に同調し、正しい完了報告を取り消して虚偽の訂正を出した）
            st, nudge = it.get("status"), it.get("nudge_ts")
            src_ch, src_ts = it.get("source_channel") or "", it.get("source_ts") or ""
            if nudge and src_ch:
                when = dt.datetime.fromtimestamp(float(nudge), dt.timezone(dt.timedelta(hours=9))
                                                 ).strftime("%m-%d %H:%M")
                link = (f"https://lipple.slack.com/archives/{src_ch}/p{nudge.replace('.', '')}"
                        f"?thread_ts={src_ts}&cid={src_ch}")
                facts.append(f"あなたは{when}に対象スレッドへ修正依頼を実際に投稿済み（{link}）。"
                             "「投稿していない」という前提は事実に反する＝同調せず、このリンクを添えて訂正する。")
                if st == "retracted":
                    facts.append("その後この投稿は誤りとして取り消し注記済み。")
            elif st == "pending":
                facts.append("対象スレッドへはまだ何も投稿していない（裁定待ち）。")
            elif st == "bundled":
                facts.append("この指摘は個別には出さず、まとめ指摘（複数件を1本のテキスト）として送信済み。"
                             + (f"まとめの投稿: {it.get('bundle_link')}" if it.get("bundle_link") else ""))
            elif st in ("reject", "gone", "already_fixed", "unactionable", "expired"):
                facts.append(f"この提案は{st}でクローズ済み＝対象スレッドへの投稿はしていない。")
            if st == "completed":
                facts.append(f"あなたは対象投稿の修正を確認し、完了通知を出し済み（修正した人={tgt}さん）。")
            # 対象投稿の「現在の実物」を接地（2026-07-24 実バグ: 誤検知の提案に「切れてる？」と
            # 聞かれ、実物を見ずに検知結果を反復＋「後で確認して返します」と実行主体の無い約束をした）
            if src_ch and src_ts:
                try:
                    src_root = next((x for x in source.read_thread(src_ch, src_ts)
                                     if x.get("ts") == src_ts), None)
                    if src_root is None:
                        facts.append("対象の投稿は現在は削除されている。")
                    else:
                        body = (src_root.get("text") or "").replace("\n", " ")
                        facts.append(f"対象投稿の現在の実物（先頭300字）:「{body[:300]}」"
                                     "——『切れている？』『直っている？』等の確認は、検知結果ではなく"
                                     "この実物だけを根拠に答える（実物と検知が食い違えば誤検知と認めて却下を促す）。")
                        fnd = it.get("verify_found") or ""
                        if fnd:
                            facts.append(f"検知語「{fnd}」は対象投稿に"
                                         + ("まだ残っている。" if fnd in (src_root.get("text") or "")
                                            else "もう存在しない（修正済みか誤検知）。"))
                except Exception:
                    pass
        for k, v in pend.items():
            if v.get("source_ts") == root and v is not it:
                facts.append(f"このスレッドの投稿への裁定（提案{k}）: 状態={v.get('status')}・"
                             f"あなたの依頼文:「{(v.get('final_text') or v.get('draft') or '')[:120]}」")
    except Exception:
        pass
    try:
        intake = runtime.load_json("chiaki_intake.json", {"items": {}}).get("items", {})
        for v in intake.values():
            if v.get("thread_root") == root:
                urls = v.get("page_urls") or ([v["page_url"]] if v.get("page_url") else [])
                line = f"起票の状態: {v.get('status')}"
                if urls:
                    line += f"・登録済み: {' '.join(urls)}"
                props = v.get("proposals") or []
                if props and v.get("status") == "awaiting_confirm":
                    line += "・提示中の案: " + "／".join((p.get("要約") or "")[:60] for p in props)
                facts.append(line)
    except Exception:
        pass
    try:
        codex = runtime.load_json("codex_threads.json", {"items": {}}).get("items", {}).get(root)
        if codex:
            facts.append(f"このスレッドのCodex作業: {codex.get('summary', '')}・ブランチ{codex.get('branch', '')}"
                         + ("・反映依頼を記録済み" if codex.get("deploy_requested") else "")
                         + "。本番反映はClaude Codeのレビュー後。")
            if codex.get("last_output"):
                facts.append(f"Codexの直前の報告: {codex['last_output'][:600]}")
    except Exception:
        pass
    try:
        # task-follow のリマインドA送信記録（キー=A:ch:root:report_ts）＝「これどういうロジックで
        # リマインドした？」に事実で答えるため（2026-07-10 a040 スレッドの実質問）
        for k, v in runtime.load_json("task_follow.json", {}).items():
            parts = k.split(":")
            if len(parts) == 4 and parts[0] == "A" and parts[1] == ch and parts[2] == root:
                sent_ts = float(v.get("ts") if isinstance(v, dict) else v or 0)
                when = dt.datetime.fromtimestamp(sent_ts, dt.timezone(dt.timedelta(hours=9))
                                                 ).strftime("%m-%d %H:%M") if sent_ts else "?"
                facts.append(f"このスレッドの「報告の確認をお願いします！」（{when}）はあなたが出したリマインドA"
                             "（task-followスキル・平日8:50の定時実行）。ロジック=スレッド内の最新の完了報告で"
                             "メンションされた責任者が、翌営業日になっても返信していない場合に確認を依頼"
                             "（1つの報告につき1回だけ・kanryoスタンプ済みやスレッドURL付きの進捗共有は対象外）。")
    except Exception:
        pass
    try:
        quota = runtime.load_json("codex_quota.json", {})
        if quota.get("blocked"):
            facts.append("システム状態: ChatGPTプランのCodex利用上限に到達中＝新規のCodex実装は当面不可"
                         "（コード修正はClaude Codeが代行する運用）。")
    except Exception:
        pass
    try:
        # 却下学習の可視化（2026-07-24 Issue「10. 運用の磨き」）＝「何を学習してる？」に事実で答える
        rl = [r for r in runtime.read_jsonl("reject_learn.jsonl") if r.get("found")]
        if rl:
            recent = "、".join(f"「{r['found']}」" for r in rl[-8:])
            facts.append(f"却下学習済みの検知語（誤検知として再指摘しない・新しい順最大8件）: {recent}。"
                         "誤って学習した語を外す作業はClaude Code側＝依頼はIssueとして受ける。")
    except Exception:
        pass
    return facts


def build_convo(ch: str, root: str, limit: int = 20) -> str:
    try:
        thread = source.read_thread(ch, root)
    except Exception:
        thread = []
    lines = []
    for x in thread[-limit:]:
        uid = x.get("user_id") or ""
        who = "Chiaki AI（あなた）" if uid == runtime.CHIAKI_SELF else display_name(uid)
        lines.append(f"- {who}: {(x.get('text') or '')[:250]}")
    return "\n".join(lines) or "（スレッドなし）"


def decide(ch: str, root: str, m: dict, mode: str, extra_facts: list[str] | None = None):
    """統一判断。返り値＝{"action", "reply", "proposals", "instruction", "company", "codex"} / None。
    判断を実行に採用した呼び側は commit() を呼んで会話台帳に残す（Phase C）。"""
    global _last
    _last = None  # 前回の未採用の判断が誤って記録されないように毎回リセット
    try:
        from lib import llm
    except Exception:
        return None
    allowed = MODES.get(mode)
    if not allowed:
        return None
    convo_txt = build_convo(ch, root)
    facts = (thread_facts(ch, root) + _task_link_facts(convo_txt, m.get("text") or "")
             + (extra_facts or []))
    facts_txt = "\n".join(f"- {f}" for f in facts) or "- （特になし）"
    actions_txt = "\n".join(f"- {a}: {ACTIONS[a]}" for a in allowed)
    mem = memory()
    prompt = (
        "あなたは Chiaki AI（Lipple の業務観測AI）。Slackで戸田さんと自然に会話しながら業務を進めます。\n"
        "規約: です・ます調／感嘆符は全角！／太字や*は使わない／@メンションは書かない／絵文字なし／"
        "1〜5文で簡潔に／定型の案内文・同じ言い回しを繰り返さない／知らないことは推測せず正直に言う／"
        "内部の取得・表示の都合（文字数の切り詰め・ログの形式・状態ファイル名など）は発話に出さない／"
        "「あとで確認して改めて返します」のような、この場で実行主体の無い約束をしない"
        "（確認は事実ブロックにある材料で今答える。材料が無ければ無いと正直に言う）。\n"
        "あなたが書き込めるNotion: Rule Registry（自分の言葉のルール）・Issue_DB（不具合バックログ）・"
        "社内レギュレーション_DB。それ以外のDB・ページは権限（共有）が無い＝頼まれたら共有してもらえれば"
        "対応できると正直に案内する。\n"
        "「さっきの件」「昨日の話」のような指示語は、長期記憶と別スレッドのやりとりも踏まえて解釈する。\n\n"
        f"# あなたの長期記憶（これまでの決定・戸田さんの好み・注意点）\n{_notes_text(mem)}\n\n"
        "# このスレッドでのあなたの状態・行動（システム記録＝事実。これと矛盾する返答をしない。"
        "相手の発言がこの記録と食い違うときは、同調せず記録を根拠に丁寧に訂正する。"
        f"自分が「した／していない」は必ずこの記録だけを根拠に答える）\n{facts_txt}\n\n"
        f"# 直近の別スレッドでのやりとり（新しい順）\n{_cross_thread_text(mem, root)}\n\n"
        f"# スレッドのやりとり（古い順）\n{convo_txt}\n\n"
        f"# 最近の修正報告（あなた自身の不具合と直した内容の記録・新しい順）\n{fix_reports()}\n\n"
        f"# 新しい発話（戸田さん）\n{(m.get('text') or '')[:600]}\n\n"
        f"# 取れるアクション（この中から1つ）\n{actions_txt}\n\n"
        "JSON のみで返す: {\"action\": \"...\", \"reply\": \"...\", \"proposals\": [], "
        "\"instruction\": \"\", \"company\": {}, \"codex\": true}"
    )
    llm.reset_used()
    out = llm.gpt(prompt, max_tokens=900) or ""
    # GPT不通（Haiku代替）の間は判断をさせない＝一時的なことが多いので本線の復帰を待って再試行
    # （2026-07-13 9:48 不通の瞬間に旧定型文が出て「うまく汲み取れませんでした…」と突き放した実バグ。
    # 30秒経過時は _progress_watch が「考え中」を出すので沈黙にはならない）
    for _ in range(2):
        if "代替" not in (llm.last_used() or ""):
            break
        time.sleep(20)
        llm.reset_used()
        out = llm.gpt(prompt, max_tokens=900) or ""
    if "代替" in (llm.last_used() or ""):
        if mode == "initial" and f"<@{runtime.CHIAKI_SELF}>" not in (m.get("text") or ""):
            return None  # 呼びかけでない投稿は従来ロジックへ（不調の断り文で騒がない）
        llm.reset_used()  # 固定文＝モデルタグを付けない
        return {"action": "answer", "degraded": True,
                "reply": "すみません、いま応答の本線（GPT）が不調で、正しく汲み取れない状態です。"
                         "少し時間をおいて、もう一度お願いします！"}
    mm = re.search(r"\{.*\}", out, re.S)
    if not mm:
        return None
    try:
        d = json.loads(mm.group(0))
    except Exception:
        return None
    action = d.get("action")
    if action not in allowed:
        return None
    if action != "silent" and not (d.get("reply") or "").strip():
        return None
    d["reply"] = (d.get("reply") or "").strip()
    jst = dt.datetime.fromtimestamp(runtime.now_ts(), dt.timezone(dt.timedelta(hours=9)))
    gist = ""
    if action in ("propose", "revise", "file"):
        gist = "／".join((p.get("要約") or "")[:40] for p in (d.get("proposals") or [])
                        if isinstance(p, dict))[:120]
    elif action in ("edit_post", "codex_continue"):
        gist = (d.get("instruction") or "")[:120]
    _last = {"ts": runtime.now_ts(), "dt": jst.strftime("%m-%d %H:%M"), "ch": ch, "root": root,
             "mode": mode, "m_ts": m.get("ts") or "", "said": (m.get("text") or "")[:160],
             "action": action, "reply": d["reply"][:160], **({"gist": gist} if gist else {})}
    return d


def already_replied(ch: str, m_ts: str) -> bool:
    """この発話（ch, ts）に会話コア経由で返答済みか。intake と codex-runner など複数システムから
    同じ発話が見える構造での二重発話を防ぐ最終ガード（2026-07-13 同内容2連投の再発防止）。"""
    if not m_ts:
        return False
    try:
        return any(e.get("ch") == ch and e.get("m_ts") == m_ts and e.get("action") != "silent"
                   for e in memory().get("ledger") or [])
    except Exception:
        return False
