#!/usr/bin/env python3
"""apply-ruling（§6 裁定の実行＋完了追跡＋学習／決定論 polling・判定時のみ Haiku）。

Phase1 裁定: #8902 の pending スレッドの戸田さん最新返信を解釈し実行
  GO単独 → 下書きそのまま投稿 ／ 却下 → 出さない ／ それ以外 → Haiku解釈で最終文面を投稿
  投稿したら status=awaiting_completion（nudge_ts 記録）。却下は status=reject。
  事後報告は @Chiaki AI セルフメンション＋実投稿リンク（#8902）。
Phase2 完了追跡: awaiting_completion の対象スレッド(#5035等)で対象者が chiaki にメンション返信
  （＝修正完了の報告）したら → 対象者へお礼（対象スレッド）＋戸田さんへ完了通知（#8902・該当リンク）。
  status=completed。
裁定/完了は rulings.jsonl、文面変更は style_corrections.jsonl に学習。
cron: */1 9-19 * * 1-5（--no-agent --script apply_ruling.py）。
"""
import hashlib
import os
import re
import sys
from pathlib import Path
sys.path.insert(0, os.environ.get("HERMES_LIB") or str(Path(__file__).resolve().parents[5]))
from lib import ledger, observe, runtime, source  # noqa: E402

TEAM = "lipple"  # Slack ワークスペース subdomain（permalink 用）
GO_EXACT = runtime.RULING_GO  # 裁定語の正本はruntime（intake・listenerと共有）
# 却下＝却下語が文の主旨のときだけ（編集指示の中の部分一致で無音却下しない＝無音失敗禁止）。
REJECT_EXACT = runtime.RULING_REJECT
_REJECT_SUFFIX = ("却下で", "なしで", "見送りで", "見送りです", "スルーで", "ボツで",
                  "は却下", "は見送り", "は不要")
_EDIT_VERB_RE = re.compile(r"足して|書い|直して|削って|消して|短く|長く|丁寧|強め|弱め|"
                           r"変えて|加えて|入れて|にして|ください|して欲し|してほし|まとめ|やわらか|柔らか")
# 質問・困惑（裁定ではない）＝ #5035 へ誤爆させず skip する手掛かり
QUESTION_WORDS = ("どういうこと", "どういう意味", "意味がわからない", "意味が分から",
                  "理解できない", "なぜ", "どうして", "意味不明", "よくわからない", "よくわから")
# 理由付き却下（「却下。これは本当の人物名。」）＝先頭が却下語＋続きの理由文。却下として裁定し、
# 理由は reject_learn.jsonl へ学習＝同じ指摘を繰り返さない（2026-07-23 戸田「次回指摘しないように
# する仕組みをつくる」。従来は interpret 扱いで裁定されず item が pending のまま残っていた=7/20実例）
_REJECT_LEAD_RE = re.compile(r"^(?:却下|見送り|ボツ|ぼつ|NG|ng|やめ)[。、．.！!\s　]+(\S[\s\S]*)$")
# お礼・相づち（裁定でも指示でもない）＝skip。「ありがとう！」だけの返信が interpret 扱いで
# Haiku文面生成→対象スレッドへの投稿まで進み得た穴の封鎖（2026-07-23 監査レビューで確定・
# #8902で指摘事項として報告済みの件）
ACK_EXACT = {"ありがとう", "ありがとうございます", "ありがとうございました", "ありがと", "あざす",
             "感謝", "感謝です", "助かる", "助かります", "助かりました", "たすかる", "たすかります",
             "さすが", "さすがです", "ナイス", "おつかれさま", "おつかれさまです", "おつかれさまでした",
             "お疲れ様です", "お疲れ様でした", "お疲れさまです", "お疲れさまでした"}
# 対象者の完了報告とみなすキーワード（chiaki へのメンションが無い場合の保険）。
# 完了形に限定＝「これから直します」等の未来形・宣言を完了と誤認しない（監査確定バグ）。
COMPLETE_WORDS = ("直しました", "なおしました", "直しといた", "修正しました", "修正済", "修正完了",
                  "対応しました", "対応済", "できました", "やりました", "反映しました", "完了しました")
# 未来形・着手宣言＝完了報告ではない（「すぐ直します！」に「まだ反映されていない」と返さない）
_FUTURE_RE = re.compile(r"(?:直|なお|修正|対応|反映)し(?:ます|ときます|ておきます)|これから|あとで|後で|のちほど|後ほど|予定です")
REMIND_EVERY_MIN = 120  # 完了報告が来ない時の再リマインド間隔（分）。最初のリマインドも nudge から この間隔後
MAX_REMINDS = 2         # 再リマインドの最大回数（これ以上は止める＝spam防止）
STALE_AFTER_MIN = 240   # 最後の促しから この分 無反応なら stale 終端＝未対応カウント(chiaki-pdca)から外す


def _norm(s: str) -> str:
    z2h = str.maketrans("ＧＯＫＮ０１２３４５６７８９", "GOKN0123456789")
    return s.translate(z2h).replace("　", " ").strip().lower()


def _permalink(ch: str, ts: str, parent: str) -> str:
    return (f"https://{TEAM}.slack.com/archives/{ch}/p{ts.replace('.', '')}"
            f"?thread_ts={parent}&cid={ch}")


def _classify(text: str):
    """(verdict, payload)。verdict ∈ reject | go | interpret | skip。"""
    text = runtime.strip_client_signature(text or "")  # 送信アプリの自動署名（*Sent using* 〜）を外す
    t = _norm(text)
    if not t:
        return ("skip", "")
    core = re.sub(r"[\s。、!！.．…~〜ｗw笑👍🙆\U0001F300-\U0001FAFF]+", "", t)
    base = runtime.ruling_core(text)  # 「GOでお願いします」「OKです」→「go」「ok」（2026-12-16 実例）
    if core in GO_EXACT or base in GO_EXACT:
        return ("go", "")
    # 却下は『却下語が文の主旨（=core が却下語そのもの/末尾が却下語）かつ編集動詞を含まない』ときだけ。
    # 『一文足して』『やめ時の表現を直して』等の編集指示を部分一致で無音却下しない。
    if ((core in REJECT_EXACT or base in REJECT_EXACT or core.endswith(_REJECT_SUFFIX))
            and not _EDIT_VERB_RE.search(t)):
        return ("reject", "")
    if core in ACK_EXACT:
        return ("skip", "")  # お礼・相づち＝指示ではない（interpret誤実行の防止）
    lead = _REJECT_LEAD_RE.match((text or "").strip())
    if lead and not _EDIT_VERB_RE.search(lead.group(1)):
        return ("reject", lead.group(1).strip())  # 理由付き却下＝payloadに理由（学習に回す）
    # 質問・困惑（？で終わる or 疑問語）は裁定指示ではない → 投稿しない（#5035 への誤爆防止）
    if t.endswith(("?", "？")) or any(w in t for w in QUESTION_WORDS):
        return ("skip", "")
    return ("interpret", text.strip())


def _interpret(draft: str, reply: str) -> str:
    """戸田さんの指示を反映した『松永さんへ送る最終文面』を Haiku で生成。失敗時は空文字。"""
    try:
        from lib import llm
        prompt = (
            "松永さんへ送る指摘メッセージの下書きと、承認者(戸田さん)の指示があります。"
            "戸田さんの指示を反映した『松永さんへ送る最終メッセージ本文』だけを出力してください。\n"
            f"下書き: {draft}\n"
            f"戸田さんの指示: {reply}\n"
            "規則: 『そのままでGO』の意なら下書きをそのまま。別文面の指定ならそれを採用。"
            "『一文足して』『短く』『丁寧に』等の編集指示なら下書きに反映。"
            "出力は松永さんへ送る本文のみ。宛名(@)・前置き・引用符は付けない。"
        )
        return observe.enforce_regulations(_strip_fake_mentions((llm.haiku(prompt, max_tokens=220) or "").strip()))
    except Exception:
        return ""


# 実メンションは呼び側が <@U…> で付与する。生成文中の裸の @名前 は架空メンション（Haiku が
# 「@修正担当者さん」等をでっち上げた＝2026-07-01 戸田さん指摘）なので無害化。
# 行頭/空白直後の @ だけ対象＝メールアドレス(toda@lipple.co.jp)や <@U…>(直前が<) は温存。
# 「@」1文字だけ落とし後続テキストは残す＝「@修正担当者さん、本文…」型で本文まで削らない（監査確定）。
_FAKE_MENTION = re.compile(r"(?<!\S)@(?=[^\s<>])")


def _strip_fake_mentions(s: str) -> str:
    return _FAKE_MENTION.sub("", s).strip()


# 催促・お礼・再確認は routine な機械リマインド＝決定論の固定文にする（Haiku 生成だと架空メンション
# 「@修正担当者さん」や誤った時期「先週」を作る＝2026-07-01 戸田さん指摘。silence と同じ方針）。
def _thanks() -> str:
    return "修正ありがとうございます！助かりました。"


def _remind_text() -> str:
    return ("お願いした表記修正について、まだ完了のご報告をいただけていません。"
            "ご対応いただけましたら、メンションで教えてください。")


def _recheck_text() -> str:
    return ("ご報告ありがとうございます。確認したところ、まだ反映されていないようです。"
            "お手数ですが、もう一度ご確認をお願いします。")


def _verify_fixed(it: dict, replies: list):
    """修正後の対象メッセージを検証。True=直っている / False=まだ未修正 / None=検証不能。
    検知語(verify_found 例「sns」)が編集後の対象メッセージから消えていれば修正済とみなす。
    検知側(notation_check)と同じく URL/リンク/コード内はマスクして照合＝URL内の残存文字で
    「未修正」と誤判定して直した人に再確認を送り続けない（監査確定バグ）。"""
    vf = it.get("verify_found")
    if not vf:
        return None
    src_ts = it.get("source_ts")
    root = next((m for m in replies if m.get("ts") == src_ts), None)
    if root is None:
        return None
    return vf not in observe._mask_noncontent(root.get("text", ""))


def _biz_hours(now: float) -> bool:
    """時間ベースの催促・stale通知を出してよい時間帯か（平日・祝日除く 9-20時 JST）。
    listener 経由で 24/7 走るため、cron 窓に頼らずコード側でガード（監査確定バグ：土曜深夜の催促）。"""
    import datetime as dt
    jst = dt.datetime.fromtimestamp(now, dt.timezone(dt.timedelta(hours=9)))
    return runtime.is_jp_workday(now) and 9 <= jst.hour < 20


def _save(pend: dict):
    """item の状態を変えた直後に都度保存＝途中クラッシュで『投稿済みなのに未保存』の窓を最小化
    （監査確定バグ：途中例外で同文 nudge の二重投稿）。save_json はアトミック・cron/listener は flock 排他。"""
    runtime.save_json("pending_approvals.json", pend)


def _phase_ruling(pend: dict) -> int:
    """Phase1: 戸田さんの裁定を処理。"""
    acted = 0
    items = pend.get("items", {})
    for tts, it in items.items():
        if it.get("status") != "pending":
            continue
        try:
            acted += _rule_one(pend, tts, it)
        except Exception as e:
            print(f"[apply-ruling] {tts}: ruling error {type(e).__name__}: {e} -> continue")
    return acted


def _digest(s: str) -> str:
    """承認バインディング用の内容ダイジェスト（R3・aikoの承認証明の型）。"""
    return hashlib.sha1((s or "").encode("utf-8")).hexdigest()[:12]


def _rule_one(pend: dict, tts: str, it: dict) -> int:
    replies = source.read_thread(runtime.CH_CHIAKI_MGMT, tts)
    toda = [m for m in replies if m.get("user_id") == runtime.TODA and m.get("ts") != tts]
    if not toda:
        return 0
    # 裁定発話の選定（2026-07-21 監査⑥b→2026-07-23 レビューで再修正）: 新しい順に見て、
    # お礼・質問・相づち（skip）は飛ばし、最初の「実質的な発話」を採用する。それが裸のGO/却下なら
    # 裁定として実行、編集指示（interpret）ならそれを優先する。
    # ＝「GO→ありがとう」ではGOが読まれ（⑥bの意図）、「GO→やっぱり一文足して」では新しい編集指示が
    # 勝つ（⑥bの旧実装は古い裸GOが新しい編集指示に勝って未編集ドラフトを投稿する退行だった）。
    ruling_msg, verdict, payload = None, None, None
    rev = it.get("revive")
    if rev and rev.get("ts"):
        # 失効からの復活（intakeが印を付ける・2026-08-07 戸田「これも指摘で！」）＝その発話をGO扱いで
        # 通常経路（クレーム・生存/修正済み確認・バインディング・成立確認）に乗せる
        ruling_msg = {"ts": rev["ts"], "text": rev.get("text") or "GO"}
        verdict, payload = "go", ""
        it.pop("revive", None)  # 消費（成功時に_saveで永続化・投稿失敗時は保存されず次回も残る）
    else:
        for mm in reversed(toda):
            txt = mm.get("text", "")
            v0, p0 = _classify(re.sub(r"<@U[A-Z0-9]+>", "", txt))
            if v0 == "skip":
                continue
            if v0 == "interpret" and f"<@{runtime.CHIAKI_SELF}>" in txt:
                # @メンション付きの指示は原則 intake（会話コア）の領分＝二重処理しない（2026-07-14 レビュー
                # 確定バグ: 「@Chiaki AI この文面短くして」に intake と apply が別々に反応していた）
                return 0
            ruling_msg, verdict, payload = mm, v0, p0
            break
    if ruling_msg is None:
        return 0  # 実質的な発話なし（お礼・質問のみ等）＝裁定なし・保留
    ruling_text = ruling_msg.get("text", "")
    ruling_ts = ruling_msg.get("ts") or ""
    eid = ledger.event_id(runtime.CH_CHIAKI_MGMT, ruling_ts)
    led = ledger.entry(eid)
    # R3冪等: ruled済みは再実行しない。ruling（消費開始クレーム）が新鮮な間も待つ＝
    # 対象スレッド投稿→保存の間のクラッシュで毎分同じGOが再実行される窓を閉じる
    # （2026-07-21 監査⑤・クレームは10分で失効＝クラッシュ時も最終的には再試行される）
    if led.get("status") == "ruled":
        return 0
    if led.get("status") == "ruling" and runtime.now_ts() - float(led.get("at") or 0) < 600:
        return 0

    src_ch, src_ts = it.get("source_channel"), it.get("source_ts")
    tgt, draft = it.get("target_user_id") or "", it.get("draft", "")
    final, report = "", ""

    if verdict == "reject":
        it["status"], it["ruling_text"] = "reject", ruling_text
        report = "了解です。今回は出しません。"
        reason = (payload or "").strip()
        if reason:
            # 理由付き却下＝検知そのものが誤り（人名等）の明示＝学習して同じ指摘を繰り返さない
            # （propose/typo-scanが参照）。裸の「却下」は「今回は不要」の意味もある＝学習しない
            try:
                runtime.append_jsonl("reject_learn.jsonl", {
                    "ts": runtime.now_ts(), "kind": it.get("finding_kind", ""),
                    "found": it.get("verify_found") or "", "reason": reason,
                    "draft": (it.get("draft") or "")[:200], "thread": tts})
            except Exception as e:
                print(f"[apply-ruling] reject_learn書き込み失敗（続行）: {e}")
            report = "了解です。今回は出しません。理由も学習して、同じ指摘を繰り返さないようにします。"
    elif not (src_ch and src_ts and tgt):
        # 実行先が無い提案（停滞検知等）＝GO されても投稿できない。無音 skip で pending が
        # ゾンビ化していた（監査確定バグ）→ 1回だけ知らせて終端（unactionable）。
        it["status"], it["ruling_text"] = "unactionable", ruling_text
        report = ("この提案は対象スレッド・対象者を特定できないため、自動投稿ができません。"
                  "いったんクローズします（対応が必要でしたら手動でお願いします）。")
    else:
        # 対象の生存・現状確認＝提案からGOまで時間が空く（翌日GOもある）。削除済みの投稿への
        # スレッド返信は Slack がエラーにせずトップレベルへ落とす（2026-07-07 実バグ＝存在しない
        # 投稿への修正依頼が宙に浮き、松永さんが「どこにある？」と困惑）。
        src_msgs = source.read_thread(src_ch, src_ts)
        src_root = next((x for x in src_msgs if x.get("ts") == src_ts), None)
        found = it.get("verify_found") or ""
        if src_root is None:
            it["status"], it["ruling_text"] = "gone", ruling_text
            report = "対象の投稿が削除されていたため、修正依頼は出しませんでした。この提案はクローズします。"
        elif found and found not in (src_root.get("text") or ""):
            it["status"], it["ruling_text"] = "already_fixed", ruling_text
            report = "対象の投稿はすでに直っていたため、修正依頼は出しませんでした。この提案はクローズします。"
        if report:
            # 承認バインディング（R3）: どの提案(tts)のどの内容(digest)への裁定かを台帳に束縛
            binding = {"proposal": tts, "digest": _digest(draft), "approver": runtime.TODA,
                       "ruled_at": runtime.now_ts(), "verdict": it.get("status")}
            it["approval"] = binding
            _save(pend)
            ledger.record(eid, actor=runtime.TODA, ch=runtime.CH_CHIAKI_MGMT, thread_root=tts,
                          ts=ruling_ts, kind="ruling", owner="apply",
                          status="ruled", refs={"item_status": it.get("status"), "approval": binding})
            runtime.append_jsonl("rulings.jsonl", {
                "ts": runtime.now_ts(), "thread_ts": tts, "verdict": it["status"],
                "kind": it.get("finding_kind", ""), "original": draft,
                "final_text": "", "ruling_text": ruling_text})
            source.post_thread_reply(runtime.CH_CHIAKI_MGMT, tts, f"<@{runtime.CHIAKI_SELF}>\n{report}")
            return 1
        if verdict == "go":
            final = draft
        else:
            final = _interpret(draft, payload)
            if not final:
                print(f"[apply-ruling] {tts}: interpret failed -> leave pending")
                return 0
        # 消費開始クレーム＝対象スレッドへの投稿より先に印を打つ（2026-07-21 監査⑤: 投稿→保存の間の
        # クラッシュで毎分同じGOが再実行され二重投稿になる窓の封鎖。二重送信より未送信検知側に倒す）
        tries = int(led.get("tries") or 0) + 1
        if tries > 6:
            # 投稿の恒久失敗（アーカイブ・権限等）＝無限リトライにせず1回だけ知らせて終端
            # （2026-07-23 監査レビュー: クレーム失効→再投稿の試行が10分毎に無期限継続していた）
            it["status"], it["ruling_text"] = "unactionable", ruling_text
            binding = {"proposal": tts, "digest": _digest(draft), "approver": runtime.TODA,
                       "ruled_at": runtime.now_ts(), "verdict": "unactionable"}
            it["approval"] = binding
            _save(pend)
            ledger.record(eid, actor=runtime.TODA, ch=runtime.CH_CHIAKI_MGMT, thread_root=tts,
                          ts=ruling_ts, kind="ruling", owner="apply", status="ruled",
                          refs={"item_status": "unactionable", "approval": binding})
            runtime.append_jsonl("rulings.jsonl", {
                "ts": runtime.now_ts(), "thread_ts": tts, "verdict": "unactionable",
                "kind": it.get("finding_kind", ""), "original": draft,
                "final_text": "", "ruling_text": ruling_text})
            source.post_thread_reply(runtime.CH_CHIAKI_MGMT, tts,
                                     f"<@{runtime.CHIAKI_SELF}>\n対象スレッドへの投稿が繰り返し失敗する"
                                     "ため、この提案はいったんクローズします。チャンネルの状態"
                                     "（アーカイブ・権限）の確認が必要かもしれません。")
            return 1
        ledger.record(eid, actor=runtime.TODA, ch=runtime.CH_CHIAKI_MGMT, thread_root=tts,
                      ts=ruling_ts, kind="ruling", owner="apply", status="ruling", tries=tries,
                      note="消費開始クレーム（10分で失効）")
        posted = source.post_thread_reply(src_ch, src_ts, f"<@{tgt}>\n{final}")
        nudge_ts = posted.get("ts") if isinstance(posted, dict) else None
        if not nudge_ts:  # 投稿失敗(ok:false/network/dry)＝松永さんへ届いていない → pendingのまま（クレーム失効後に再試行）
            print(f"[apply-ruling] {tts}: nudge post returned no ts -> leave pending, retry after claim expiry")
            return 0
        link = _permalink(src_ch, nudge_ts, src_ts)
        if verdict == "interpret" and final.strip() != draft.strip():
            try:  # 学習ログの書き込み失敗で投稿後の状態保存を巻き込まない（監査⑤: 毎分再投稿ループの芽）
                runtime.append_jsonl("style_corrections.jsonl", {
                    "ts": runtime.now_ts(), "kind": it.get("finding_kind", ""),
                    "original": draft, "corrected": final})
            except Exception as e:
                print(f"[apply-ruling] style_corrections書き込み失敗（続行）: {e}")
            report = "ご指示を反映して投稿しました。学習に取り込みます。"
        else:
            report = "GO 了解です。対象スレッドへ投稿しました。"
        if link:
            report += "\n" + link
        if tgt == runtime.TODA:
            # 戸田さん本人の投稿への軽い指摘（柱3・2026-07-07）＝完了確認・リマインドはしない
            it["status"], it["completion_ts"] = "completed", nudge_ts
        else:
            it["status"] = "awaiting_completion"
        it["final_text"] = final
        it["nudge_ts"], it["ruling_text"] = nudge_ts, ruling_text
    # 承認バインディング（R3）: 実際に対象スレッドへ出した最終文面のdigestに束縛（GO=draft・
    # 文面修正=interpret後の文）。「何への承認だったか」が台帳と裁定台帳の両方に残る
    binding = {"proposal": tts, "digest": _digest(final or draft), "approver": runtime.TODA,
               "ruled_at": runtime.now_ts(), "verdict": verdict}
    it["approval"] = binding
    _save(pend)  # 投稿直後に永続化＝この後の例外でも再投稿しない
    ledger.record(eid, actor=runtime.TODA, ch=runtime.CH_CHIAKI_MGMT, thread_root=tts,
                  ts=ruling_ts, kind="ruling", owner="apply", status="ruled",
                  refs={"verdict": verdict, "item_status": it.get("status"), "approval": binding})
    runtime.append_jsonl("rulings.jsonl", {
        "ts": runtime.now_ts(), "thread_ts": tts, "verdict": verdict,
        "kind": it.get("finding_kind", ""), "original": draft,
        "final_text": final, "ruling_text": ruling_text})
    # 事後報告＝処理/独り言＝@Chiaki AI セルフメンション（戸田さんはpingしない）
    source.post_thread_reply(runtime.CH_CHIAKI_MGMT, tts, f"<@{runtime.CHIAKI_SELF}>\n{report}")
    return 1


def _phase_completion(pend: dict) -> int:
    """Phase2: 完了報告の検知＋修正の検証＋（未修正/未報告の）再リマインド。
      ・検証OK（直っている）  → 対象者へお礼＋戸田さんへ完了通知 → completed
      ・報告ありだが未修正    → 対象者へ「まだ直っていない」（1報告につき1回）
      ・未報告かつ未修正      → 時間ベースで再リマインド（最大 MAX_REMINDS 回・営業時間内のみ）
    """
    acted = 0
    items = pend.get("items", {})
    for tts, it in items.items():
        if it.get("status") != "awaiting_completion":
            continue
        try:
            acted += _complete_one(pend, tts, it)
        except Exception as e:
            print(f"[apply-ruling] {tts}: completion error {type(e).__name__}: {e} -> continue")
    return acted


def _ledger_close_thread(src_ch: str, src_ts: str, note: str) -> None:
    """対象スレッドの apply 所有の received 行を終端する（2026-07-21 監査③: 完了追跡系が台帳を
    終端せず、傍観者の発話等が恒久 received で残り、Notion控えにも未処理に見えていた）。"""
    try:
        for eid, r in ledger.load().items():
            if (r.get("owner") == "apply" and (r.get("status") or "received") == "received"
                    and r.get("ch") == src_ch and r.get("thread_root") == src_ts):
                ledger.record(eid, status="skipped", note=note)
    except Exception:
        pass


def _complete_one(pend: dict, tts: str, it: dict) -> int:
    src_ch, src_ts = it.get("source_channel"), it.get("source_ts")
    tgt, nudge_ts = it.get("target_user_id") or "", it.get("nudge_ts") or "0"
    if not (src_ch and src_ts and tgt):
        return 0
    replies = source.read_thread(src_ch, src_ts)
    if not replies:
        # スレッドが読めない＝対象が完全に消えたか一時的なAPI失敗（区別不能）。
        # 削除済みtsへの返信はトップレベルに浮くため、リマインドは出さない。
        # 3回連続（約3分）で読めなければ gone でクローズ（GO時の生存確認と同じ扱い・2026-07-07）。
        n = it.get("empty_reads", 0) + 1
        it["empty_reads"] = n
        if n >= 3:
            it["status"] = "gone"
            _save(pend)
            source.post_thread_reply(
                runtime.CH_CHIAKI_MGMT, tts,
                f"<@{runtime.CHIAKI_SELF}>\n対象の投稿が削除されたようなので、この依頼をクローズします。")
            _ledger_close_thread(src_ch, src_ts, "対象削除（gone）に伴い終端")
            return 1
        _save(pend)
        return 0
    if it.pop("empty_reads", None):
        _save(pend)
    # 最新の完了報告（chiaki へのメンション or 完了語）。未来形・着手宣言は報告扱いしない。
    # 報告者は対象者本人に限定しない＝「Aさんの投稿をBさんが直す」がありうる（2026-07-17 実バグ:
    # 実際は松下さんの修正なのに、対象者名で「松永さんが修正を完了しました」と誤通知した型の根治）。
    report = None
    for m in replies:
        uid = m.get("user_id") or ""
        if (not uid.startswith("U") or uid == runtime.CHIAKI_SELF
                or float(m.get("ts", "0")) <= float(nudge_ts)):
            continue
        txt = m.get("text", "")
        if _FUTURE_RE.search(txt) and not any(w in txt for w in COMPLETE_WORDS):
            continue  # 「すぐ直します！」等＝着手宣言。完了報告ではない（誤って「まだ反映されていない」と返さない）
        if f"<@{runtime.CHIAKI_SELF}>" in txt or any(w in txt for w in COMPLETE_WORDS):
            report = m
    fixed = _verify_fixed(it, replies)  # True=直った / False=未修正 / None=検証不能

    if fixed is True or (fixed is None and report):
        # 完了（検証OK、または検証不能だが報告あり）→ お礼＋戸田さんへ完了通知
        completer = (report or {}).get("user_id") or ""
        source.post_thread_reply(src_ch, src_ts, f"<@{completer or tgt}>\n{_thanks()}")
        done_ts = report["ts"] if report else src_ts
        it["status"], it["completion_ts"] = "completed", done_ts
        _save(pend)  # お礼投稿直後に永続化＝以降の例外で二重お礼しない
        link = _permalink(src_ch, src_ts, src_ts)  # 該当箇所（修正された元メッセージ）への直リンク
        # 通知の名義は「実際に完了報告をした人」。報告が無い完了（自動検証のみ）は人名を断定しない
        # （2026-07-10/07-17 実バグ: 名前の取り違え通知の根治＝推測で人名を書かない）。
        if completer:
            who = source.user_display_name(completer) or it.get("target_name") or "担当者"
            body = f"{who}さんが修正を完了しました。"
        else:
            body = "対象の投稿が修正されていることを確認しました（完了報告は無し・自動検証OK）。"
        source.post_thread_reply(
            runtime.CH_CHIAKI_MGMT, tts,
            f"<@{runtime.TODA}>\n{body}\n\n{link}\n\nーーーーー")
        runtime.append_jsonl("rulings.jsonl", {
            "ts": runtime.now_ts(), "thread_ts": tts, "verdict": "completed",
            "kind": it.get("finding_kind", ""), "completion_ts": done_ts})
        # 台帳の終端（監査③）: 完了報告の行を handled にし、スレッドの残り（傍観者の発話等）も掃除
        ledger.record(ledger.event_id(src_ch, done_ts), ch=src_ch, thread_root=src_ts,
                      ts=done_ts, kind="ruling", owner="apply", status="handled",
                      note="完了検知＝お礼と完了通知を送信")
        _ledger_close_thread(src_ch, src_ts, "修正依頼の完了に伴い終端")
        return 1
    if report and fixed is False:
        # 報告は来たが まだ直っていない → 同じ報告には1回だけ指摘（spam防止）
        if it.get("last_checked_report_ts") != report["ts"]:
            source.post_thread_reply(src_ch, src_ts, f"<@{tgt}>\n{_recheck_text()}")
            it["last_checked_report_ts"] = report["ts"]
            _save(pend)
            ledger.record(ledger.event_id(src_ch, report["ts"]), ch=src_ch, thread_root=src_ts,
                          ts=report["ts"], kind="ruling", owner="apply", status="handled",
                          note="報告を確認＝未修正のため再確認を依頼")
            return 1
        return 0
    # 未報告かつ未修正 → 時間ベースの再リマインド（営業時間外は出さない＝listener が24/7でも安全）
    now = runtime.now_ts()
    if not _biz_hours(now):
        return 0
    base = float(it.get("last_remind_ts") or it.get("nudge_ts") or 0)
    rc = it.get("remind_count", 0)
    if base and rc < MAX_REMINDS and (now - base) >= REMIND_EVERY_MIN * 60:
        source.post_thread_reply(src_ch, src_ts, f"<@{tgt}>\n{_remind_text()}")
        it["last_remind_ts"], it["remind_count"] = now, rc + 1
        _save(pend)
        return 1
    if base and rc >= MAX_REMINDS and (now - base) >= STALE_AFTER_MIN * 60:
        # 促しを使い切り、最後の促しから十分経っても無反応 → stale 終端。
        # chiaki-pdca の未対応カウントは pending/awaiting_completion のみ集計＝stale は自動で外れる。戸田へ1回だけ通知。
        it["status"], it["stale_ts"] = "stale", now
        _save(pend)
        link = _permalink(src_ch, src_ts, src_ts)
        source.post_thread_reply(
            runtime.CH_CHIAKI_MGMT, tts,
            f"<@{runtime.TODA}>\n促しを{MAX_REMINDS}回送っても反応がないため、いったん見送り扱い（stale）にします。\n{link}")
        _ledger_close_thread(src_ch, src_ts, "stale終端に伴い終端")
        return 1
    return 0


def _ledger_sweep(pend: dict) -> None:
    """apply所有の台帳行の定期掃除（2026-07-23 監査レビュー＝③の残穴）。終端瞬間の一括掃除だけでは
    ①提案スレッド（#8902）側の非裁定返信（GO後のお礼等） ②完了後に対象スレッドへ届く返信
    ③reject/gone等で閉じた提案の行 が誰にも終端されず恒久receivedで残り、Notion控えに「受信」が
    蓄積していた。itemの状態から「もう処理されない」行を判定してskippedで終端する。
    失効した消費開始クレーム（ruling）の残置も掃除（正常系はruledが上書き済み＝1時間超は異常残置）。"""
    try:
        items = pend.get("items", {})
        by_src = {(v.get("source_channel"), v.get("source_ts")): v for v in items.values()
                  if v.get("source_channel") and v.get("source_ts")}
        term = ("completed", "reject", "stale", "gone", "retracted", "already_fixed", "unactionable",
                "expired", "bundled")
        now = runtime.now_ts()
        for eid, r in ledger.load().items():
            if r.get("owner") != "apply":
                continue
            st, age = r.get("status") or "received", now - float(r.get("at") or 0)
            if st == "ruling" and age > 3600:
                ledger.record(eid, status="skipped", note="失効クレームの掃除")
                continue
            if st != "received":
                continue
            ch, root = r.get("ch"), r.get("thread_root")
            it = items.get(root) if ch == runtime.CH_CHIAKI_MGMT else by_src.get((ch, root))
            if it is None:
                if age > 86400:  # 対応するitemが無い（古い提案等）＝1日たったら終端
                    ledger.record(eid, status="skipped", note="対応item無し（掃除）")
                continue
            if (ch == runtime.CH_CHIAKI_MGMT and it.get("status") != "pending") or it.get("status") in term:
                ledger.record(eid, status="skipped", note="裁定済み/終端itemのスレッド掃除")
    except Exception as e:
        print(f"[apply-ruling] sweep失敗（続行）: {e}")


_EXPIRE_PENDING_SEC = 2 * 86400  # 裁定が無い提案の自動失効（2026-07-23 戸田「2日で自動失効」＝
#   投稿せず閉じる。承認扱いの自動執行ではない＝「未承認は本番不反映」の原則は維持）


def _phase_expiry(pend: dict) -> int:
    """Phase3: 2日間裁定が無い pending 提案の自動失効（クローズ・スレッドへ1回だけ通知）。
    2026-07-23 戸田決定＝裁定待ちを無期限に積まない（実測17件・最古29日が滞留していた）。"""
    acted = 0
    now = runtime.now_ts()
    for tts, it in pend.get("items", {}).items():
        if it.get("status") != "pending":
            continue
        try:
            if now - float(tts) < _EXPIRE_PENDING_SEC:
                continue
        except (TypeError, ValueError):
            continue
        it["status"] = "expired"
        acted += 1
        runtime.append_jsonl("rulings.jsonl", {
            "ts": now, "thread_ts": tts, "verdict": "expired",
            "kind": it.get("finding_kind", ""), "original": it.get("draft", ""),
            "final_text": "", "ruling_text": ""})
        try:
            source.post_thread_reply(runtime.CH_CHIAKI_MGMT, tts,
                                     f"<@{runtime.CHIAKI_SELF}>\n2日間裁定が無かったため、この提案は"
                                     "自動で失効にしました（対象スレッドへの投稿はしていません）。"
                                     "必要でしたら、もう一度お知らせください！")
        except Exception as e:
            print(f"[apply-ruling] expiry notice failed {tts}: {e}")
    return acted


def main():
    pend = runtime.load_json("pending_approvals.json", {"items": {}})
    _ledger_sweep(pend)
    if not pend.get("items"):
        print("[apply-ruling] no pending")
        return
    ruled = _phase_ruling(pend)
    completed = _phase_completion(pend)
    expired = _phase_expiry(pend)  # 裁定フェーズの後＝ぎりぎりの裁定が失効に負けない
    if ruled or completed or expired:
        runtime.save_json("pending_approvals.json", pend)
    print(f"[apply-ruling] ruled={ruled} completed={completed} expired={expired}")


if __name__ == "__main__":
    main()
