#!/usr/bin/env python3
# ledger.py — fetch_facts/*.json を照会時に毎回その場で集計する読み取り専用ツール。
#
# 設計（capture-pipeline Task G-1）: 累積台帳(_ledger.json)は作らない。GeminiとCodexの
# 敵対的レビューが独立にNO-GOを出した(「同じ事実を2箇所に書いて片方が腐る」という
# このプロジェクトの既知の失敗型そのもの／新設台帳は既存の滞留を含まない／
# 全データ20件程度で状態を永続化する技術的理由がゼロ)。
# 日別ログ fetch_facts/<日付>.json を唯一の真実とし、必要な集計は照会のたびに
# 全ファイルを読んでその場で導出する。このスクリプトは何も書き出さない。
#
# 使い方:
#   python3 ledger.py <rid>        # そのridの状態を人が読める形で出す
#   python3 ledger.py --summary    # 全体集計
#   python3 ledger.py --url <url>  # URLで引く(ridが未解決の件を調べる用)

import sys, os, glob, json, io, datetime, re

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# backfill.py と共有する既定値。ここを唯一の正本にし、backfill.py はこれを import する
# （2026-09-03 Task G-2）。
DEFAULT_MAX_ATTEMPTS = 3

# migrate_legacy_rid.py の legacy_rid_unresolved が取りうる理由コード。表示順の既定値
# （正本は migrate_legacy_rid.py の REASON_CODES。ここでは表示順序だけ持つ）。
REASON_CODE_ORDER = ("raindrop_missing", "raindrop_ambiguous", "card_rid_mismatch")

# 読み先は fetch_content.py の書き先と必ず同じ解決規則にする（環境変数名も同一）。
# ここを揃えないと、FETCH_FACTS_DIR を指して取得した分を照会側が見に行かず、
# 「取ったのに引けない」という観測装置として最悪の食い違いが起きる。
FACTS_DIR = os.environ.get("FETCH_FACTS_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fetch_facts")


def _load_all_records():
    """fetch_facts/*.json を全ファイル読み、各レコードに day を付けて1本のリストにする。
    壊れたファイルがあっても他のファイルの集計を止めない(完走優先)。"""
    records = []
    for path in sorted(glob.glob(os.path.join(FACTS_DIR, "*.json"))):
        day = os.path.splitext(os.path.basename(path))[0]
        try:
            with io.open(path, encoding="utf-8") as f:
                store = json.load(f)
        except Exception as e:
            print("WARN: 読み込み失敗のためスキップ: %s (%s)" % (path, e), file=sys.stderr)
            continue
        if not isinstance(store, dict):
            print("WARN: トップレベルがdictでないためスキップ: %s" % path, file=sys.stderr)
            continue
        for url, rec in store.items():
            if not isinstance(rec, dict):
                print("WARN: レコードがdictでないためスキップ: %s / %s" % (path, url),
                      file=sys.stderr)
                continue
            rec = dict(rec)
            rec["_day"] = day
            rec.setdefault("url", url)
            records.append(rec)
    return records


# 旧レコード(raindrop_id キー自体が無い)を照会時に救済するための逆引き。
# これが無いと、いま最も回収したい既存の滞留分が rid で1件も引けない
# （2026-09-02 Codexの敵対的レビューで発見）。
# 逆引きロジックは fetch_content.py 側を唯一の正本とし、ここでは import して使う。
# 同じ正規化規則を2箇所に書くと必ず片方が腐る。
try:
    from fetch_content import _resolve_rid as _fc_resolve_rid
except Exception as _e:      # 依存が無い環境でも照会自体は動かす(完走優先)
    _fc_resolve_rid = None
    print("WARN: fetch_content から rid 逆引きを読み込めないため、旧レコードの"
          "rid 救済は行わない: %s" % _e, file=sys.stderr)


# 旧レコードの救済は**既定オフ**。
# 救済結果は captures.json の最新状態しだいで変わるので、記録時の事実ではない。
# 既定で混ぜると「rid=X の履歴」という照会に、後日変わりうる（＝誤りうる）答えを
# 返すことになる。既定では再現可能な事実だけを答え、救済は --include-legacy で
# 明示的に求められたときだけ行う（2026-09-02 Codex 1周目と3周目の指摘の両立）。
INCLUDE_LEGACY = False


def _effective_rid(rec):
    """レコードの raindrop_id を返す。無ければ、まず backfill_rid（backfill.py が
    検証済みで付与した事実。2026-09-03 CEO決定・4周目レビュー対応）を見る。それも
    無ければ（--include-legacy 時のみ）captures.json で救済を試みる。
    戻り値: (rid or None, source文字列)。救済時は 'legacy_<元のsource>'。
    ⚠️ backfill_rid を使っても rid_source は変えない（子が記録した rid 解決の
    事実＝'unresolved' 等をそのまま保つ。rid 解決できた、という嘘をつかない）。"""
    rid = rec.get("raindrop_id")
    if isinstance(rid, int):
        return rid, _rid_source_of(rec)
    backfill_rid = rec.get("backfill_rid")
    if isinstance(backfill_rid, int):
        return backfill_rid, _rid_source_of(rec)
    if not INCLUDE_LEGACY or _fc_resolve_rid is None:
        return None, _rid_source_of(rec)
    try:
        resolved, src = _fc_resolve_rid(rec.get("url", "") or "")
    except Exception:
        return None, _rid_source_of(rec)
    if isinstance(resolved, int):
        return resolved, "legacy_" + src
    return None, _rid_source_of(rec)


def _has_solid_rid(rec):
    """raindrop_id（記録時点の事実）または backfill_rid（backfillが検証済みで
    付与した事実）のどちらかが int であること。captures.json による後追い救済
    (--include-legacy) はここに含めない（再現性が無い投機的な結び付けのため。
    2026-09-03 4周目レビュー対応）。"""
    if isinstance(rec.get("raindrop_id"), int):
        return True
    if isinstance(rec.get("backfill_rid"), int):
        return True
    return False


def _group_key(rec):
    """レコードのグルーピングキーを決める。
    raindrop_id が解決できていれば ("rid", <int>)、できていなければ ("unresolved", <url>)。
    旧レコードは照会時に captures.json で救済を試み、それでもダメなら unresolved。"""
    rid, _ = _effective_rid(rec)
    if isinstance(rid, int):
        return ("rid", rid)
    return ("unresolved", rec.get("url", ""))


def _rid_source_of(rec):
    """rid_source を返す。キー自体が無い旧レコードは '(missing)' として扱う
    (サマリで「旧レコードで欠落」件数として明示するため)。"""
    if "rid_source" not in rec:
        return "(missing)"
    return rec.get("rid_source") or "(missing)"


# ---------- reason_kind 導出 ----------
# コードで機械的に確定できるものだけ permanent と言い切り、できないものは正直に unknown と出す。

# 動画理解を諦めた理由コード → 恒久/一過性。
# fetch_content.py は「どの経路で諦めたか」という事実だけを記録し、この分類は持たない
# （導出ラベルを一次データに焼き付けない）。分類を変えたいときはここだけを直す。
# ⚠️ この表は「再取得する価値があるか」の判定であって、道徳的な恒久性ではない。
# gemini_unavailable(APIキー未設定)は設定を直せば解決するが、直すまでは何度取り直しても
# 同じなので permanent 側に置く。分類は毎回「最新レコード」から導出し直すので固定化しない。
# ただし GEMINI_OUTAGE_DAYS の期間だけは例外（下の _is_gemini_outage を見ること）。
_VIDEO_REASON_KIND = {
    "instagram_reel_abandoned": "permanent",   # 2026-08-23 の構造的断念（設計値）。
    # 2026-09-20 以降は新規発行されない歴史的コード。既存レコードが持つ歴史的コードで、
    # ユーザー裁定により既存レコードは据え置き（再取得対象に復活させない）。
    "instagram_relay_unavailable": "transient",  # 中継(kkinstagram.com)がmp4 URLを返さ
    # なかった(HTTPエラー・タイムアウト・Location無し・例外)。中継の一時的な不調の可能性がある。
    "instagram_relay_not_video":   "transient",  # 中継は応答したが転送先がfbcdn系のmp4
    # でない(本家instagram.comへ送り返された等)。そのときの応答であって動画そのものではない。
    "instagram_relay_thumbnail_only": "transient",  # 中継がサムネJPEGしか返さない(動画の実体が
    # 取れないリール)。bad_content_type と同じ扱い＝既存の試行上限(DEFAULT_MAX_ATTEMPTS=3)で止まる。
    # 新しい仕組みは作らない(permanent にすると、中継が後日直ったリールも二度と取らなくなる)。
    "host_not_allowed":         "permanent",   # SSRF対策で意図的に拒否
    "too_large":                "permanent",   # 上限超過。同じ動画なら次回も超える
    "no_mp4_variant":           "permanent",   # mp4実体が無い（HLSのみ等）
    "gemini_unavailable":       "permanent",   # APIキー未設定/ライブラリ未導入
    "understanding_disabled":   "permanent",   # 呼び出し側が意図的に理解を切っている
    # ⚠️ bad_content_type を permanent にしてはいけない（2026-09-02 Codex指摘）。
    # 「動画でないものが返ってきた」のは**そのときのレスポンス**であって動画そのものではない。
    # CDN・署名URL・WAF が一時的に HTMLエラーページや application/octet-stream を返すことが
    # あり、恒久扱いにすると後続ランで取れるはずのものを切り捨てる。
    "bad_content_type":         "transient",
    "gemini_timeout":           "transient",   # 100秒待ちで諦めた
    "deadline_skipped":         "transient",   # 件単位の時間予算(440秒)が尽きて始めなかった
    "truncated_download":       "transient",   # 接続断
    "gemini_quota":             "transient",   # 無料枠切れ。翌日戻る
    "gemini_empty_response":    "transient",   # 例外は無いが中身が空
    "gemini_model_not_found":   "transient",   # モデルが使えない(404)。モデルを直せば読める
}


# 2026-10-06〜10-13 の夜は、クラウドで google-genai の import が失敗していた（pip と
# python3 が別インタプリタ）ため、キーはあったのに全件 gemini_unavailable になった。
# 10-14 に修正済み。この期間の記録だけは「環境側の障害」で、取り直す価値があるので
# transient 扱いにし、試行回数にも数えない（数えると、同期間前の ServerError と合わせて
# 3回に達した件が即 exhausted になり、回収できない）。期間外の gemini_unavailable
# （本当にキーが無い夜）は従来どおり permanent のまま＝毎晩の無駄撃ちは起きない。
# 期間は _day（fetch_facts の日付ファイル名）で比べる。
GEMINI_OUTAGE_DAYS = ("2026-10-06", "2026-10-13")


def _is_gemini_outage(rec):
    return (rec.get("video_reason") == "gemini_unavailable"
            and GEMINI_OUTAGE_DAYS[0] <= (rec.get("_day") or "") <= GEMINI_OUTAGE_DAYS[1])


# モデル自体が使えない(generate_content が 404)ときの理由コード。正本は fetch_content.MODEL_GONE
# （ledger は fetch_content を読めない環境でも動かすので、文字列をここにも置く。一致はテストで見る）。
MODEL_GONE = "gemini_model_not_found"

# 2026-11-04 に固定した gemini-2.5 系が「過去に使っていた利用者だけ」に制限されていて、主・予備とも
# 全件 404 になった。この版の取得側は専用コードを持たず exception:ClientError:404 と書いた。
# 日付でなく版で絞る: 直した版が動き始めた時点で自動的に対象外になる（終わりの日を書かなくてよい）。
_MODEL_404_FETCHER = "2026-11-04.1"
_MODEL_404_CODE = "exception:ClientError:404"


def _is_model_outage(rec):
    """その試行が「モデルが使えない」せいで失敗したか。件のせいではないので試行に数えない。

    数えると、障害の間に全件が試行上限に達し、モデルを直しても二度と取り直されない
    （2026-11-04〜12-23 に83件がこうなった）。毎晩の無駄撃ちは backfill.py が1件目で止める。
    """
    codes = [c for c in (rec.get("video_reason"), rec.get("image_reason")) if c]
    if MODEL_GONE in codes:
        return True
    if rec.get("fetcher_version") == _MODEL_404_FETCHER and _MODEL_404_CODE in codes:
        return True
    # 主が 404 で、予備も混雑・枠切れなどで読めなかった回（主が生きていれば読めたはず）
    return (rec.get("primary_reason") == MODEL_GONE and bool(rec.get("fallback_reason"))
            and any(c.startswith(("exception:", "gemini_")) for c in codes))


def _video_reason_kind(rec):
    """video_reason コードから恒久/一過性を引く。未知コード・未記録は None（＝判定不能）。"""
    code = rec.get("video_reason") or ""
    if not code:
        return None
    if _is_gemini_outage(rec):
        return "transient"
    if code in _VIDEO_REASON_KIND:
        return _VIDEO_REASON_KIND[code]
    if code.startswith("exception:"):
        return "transient"     # ネットワーク断・API仕様変更等。次回取れる可能性がある
    return None                # 知らないコード。推測しない


# 取得失敗(ok:false)の理由コード(fail_reason) → 恒久/一過性/unknown。
# fetch_content.py は「どの経路で・なぜ失敗したか」という事実だけを記録し、この分類は
# 持たない（導出ラベルを一次データに焼き付けない。_VIDEO_REASON_KIND と同型）。
# ⚠️ permanent は「構造的に再取得しても無駄と確信できるもの」に限定する
# (2026-09-03 CEO確定事項)。og:meta無し系(IG/Threads/YouTube)・JSON parse失敗・DNS失敗・
# タイムアウト・接続失敗はコードは付けるが transient/unknown 止まり＝広げない。
_FAIL_REASON_KIND = {
    "x_article_direct_link":  "permanent",  # 告知ツイートのstatus IDが無い(構造的)
    "x_tweet_id_unparsable":  "permanent",  # URLからtweet idを抽出できない(構造的)
    "x_syndication_empty":    "transient",  # syndication APIが空/status不明で応答
    "x_syndication_bad_json": "transient",  # syndication APIのJSON parse失敗
    "instagram_empty":        "transient",  # 通信自体が失敗しstatusが得られなかった
    "instagram_no_og_meta":   "unknown",    # JS殻/ログイン壁の可能性。構造的と確信できない
    "threads_no_og_meta":     "unknown",    # 同上
    "youtube_no_og_meta":     "unknown",    # 同上
    "unsupported_scheme":     "permanent",  # http/https以外(構造的)
    "bad_host":                "permanent",  # ホスト名を抽出できない(構造的)
    "ssrf_rejected":           "permanent",  # private/reserved IPへの接続拒否(構造的)
    "dns_failed":               "transient", # DNS解決失敗。一過性の可能性がある
    "timeout":                  "transient",
    "connect_failed":           "transient",
    "too_many_redirects":       "transient",
    "web_empty":                "transient", # 通信自体が失敗しstatusが得られなかった
}


# 画像の読み取りを諦めた理由のうち、再取得しても無駄なもの。それ以外は一過性。
_IMAGE_PERMANENT_REASONS = {"host_not_allowed", "too_large", "gemini_unavailable"}


def _fail_reason_kind(rec):
    """fail_reason コードから恒久/一過性/unknownを引く。コード無し→None。
    "<prefix>_http_<st>" は前方一致で判定し、<st>が404/410ならpermanent、
    それ以外の数値ならtransient。未知コード→None（推測しない。_video_reason_kind と同じ流儀）。
    """
    code = rec.get("fail_reason") or ""
    if not code:
        return None
    if code in _FAIL_REASON_KIND:
        return _FAIL_REASON_KIND[code]
    m = re.match(r"^.+_http_(\d+)$", code)
    if m:
        st = int(m.group(1))
        return "permanent" if st in (404, 410) else "transient"
    return None                # 知らないコード。推測しない


# fetcher が再取得しても埋められない欠損キー(=構造的な穴)。
# 「これ**だけ**が欠けているなら再取得は無駄」を表す集合であって、
# 1つでも含まれていれば permanent、という意味ではない(部分一致で判定しない)。
_STRUCTURAL_MISSING = {
    "image_content",      # 画像の読み取りに失敗したまま残る欠損。失敗が一過性なら image_reason で transient に
    # 上書きする(_reason_kind 参照)。image_reason が無い旧記録は従来どおり構造的扱い
    "visual_content",     # 同上
    "audio_content",      # 同上
    "article_body_tail",  # 本文上限による設計上の切り詰め。再取得しても同じ
}


def _reason_kind(rec):
    route = rec.get("route", "")
    url = rec.get("url", "") or ""
    missing = rec.get("missing") or []

    # 理由コードが記録されていれば、URL形からの推測より優先する（こちらが一次の事実）
    if "video_content" in missing:
        kind = _video_reason_kind(rec)
        if kind:
            return kind

    # fail_reason(取得失敗の理由コード)から分類が引ければそれを使う。
    # ok:true のレコードにfail_reasonが入ることは無い前提だが、念のため ok:false 限定にする
    # (2026-09-03 追加)。
    if not rec.get("ok"):
        kind = _fail_reason_kind(rec)
        if kind:
            return kind

    if route == "instagram" and "/reel/" in url and "video_content" in missing:
        # 2026-08-23の構造的断念による設計値。Brain/decisions/2026-08-23-instagram-reel-video-give-up.md
        # ⚠️ 2026-09-20 Reel動画取得復活後もこの分岐は残す（消さないこと）。ここに到達するのは
        # _video_reason_kind() が None を返した場合＝**理由コードを持たない2026-09-02以前の
        # レガシーレコード専用**。新コード(instagram_relay_unavailable/not_video等)を持つ
        # レコードは上の `if "video_content" in missing: kind = _video_reason_kind(rec)` で
        # 先に transient に分類されるため、ここには到達しない。ユーザー裁定「既存は据え置き」を
        # 満たすのはこの分岐なので、「緩め忘れ」と誤解して削除しないこと。
        return "permanent"
    if rec.get("ok") and missing and set(missing) <= _STRUCTURAL_MISSING:
        # 画像の読み取りが一過性の理由で失敗した記録(image_reason あり)は取り直す価値がある。
        # 試行は既存の上限(DEFAULT_MAX_ATTEMPTS)で止まる。Instagram の画像投稿は欠損を
        # image_content でなく visual_content と書く（Threads は image_reason を持たないので入らない）。
        ir = rec.get("image_reason")
        if ir and {"image_content", "visual_content"} & set(missing) \
                and ir not in _IMAGE_PERMANENT_REASONS:
            return "transient"
        # 構造的な穴だけが欠けている。再取得しても同じ結果になる
        return "permanent"
    if not missing and rec.get("depth") == "full":
        return "none"
    # 上記以外(X動画のvideo_content、transcript、article_body、fetch_failed等)は
    # 恒久側と一過性側が現状のコードでは区別できない。推測で埋めない。
    return "unknown"


def _is_unknown_video_content(rec):
    """reason_kindがunknownの中でも「X動画のvideo_content」に該当するか。

    2026-09-02 に `video_reason` を導入するまで、`_gemini_video_understanding()` の
    早期returnが全部同じ空文字に潰れており、恒久側(許可外ホスト・サイズ超過)と
    一過性側(タイムアウト・例外・切断)が区別できなかった。理由コードを持つレコードは
    _video_reason_kind() で分類されるので、ここに残るのは**理由コードを持たない旧レコード**
    と**未知のコード**だけ。その件数自体が「まだ測れていない量」の指標になる。"""
    return rec.get("route") == "x" and "video_content" in (rec.get("missing") or [])


def _attempt_seq_of(rec):
    """そのレコードが「その日に何回目の取得だったか」。旧レコードは1回とみなす。"""
    try:
        n = int(rec.get("attempt_seq", 1))
    except (TypeError, ValueError):
        return 1
    return n if n >= 1 else 1


def _build_groups(records, max_attempts=DEFAULT_MAX_ATTEMPTS):
    """既存呼び出し元(cmd_rid/cmd_url/cmd_summary)は max_attempts を渡さず、既定値3で
    動く。既存の state 値(resolved/open/permanent)の意味は変えない。exhausted は
    その場で計算する派生フラグとして dict に足すだけ（一次データには焼き付けない）。"""
    groups = {}
    for rec in records:
        key = _group_key(rec)
        groups.setdefault(key, []).append(rec)

    summary = {}
    for key, recs in groups.items():
        recs_sorted = sorted(recs, key=lambda r: r.get("fetched_at") or "")
        latest = recs_sorted[-1]
        fetched_ats = [r.get("fetched_at") for r in recs_sorted if r.get("fetched_at")]
        reason_kind = _reason_kind(latest)
        depth = latest.get("depth")
        if depth == "full":
            state = "resolved"
        elif reason_kind == "permanent":
            state = "permanent"
        else:
            state = "open"
        # 日別ログはURLキーのdictなので、同日2回目は1回目のレコードを上書きする。
        # 残るのは最後の1レコードだけなので len() では回数を取りこぼす。
        # fetch_content 側が引き継いでいる attempt_seq を足して実試行回数にする
        # （attempt_seq を持たない旧レコードは1回とみなす）。
        # 環境障害の期間の gemini_unavailable（GEMINI_OUTAGE_DAYS）と、モデルが使えない回
        # （_is_model_outage）は試行に数えない。
        attempt_count = sum(_attempt_seq_of(r) for r in recs_sorted
                            if not _is_gemini_outage(r) and not _is_model_outage(r))
        exhausted = state == "open" and attempt_count >= max_attempts
        summary[key] = {
            "key": key,
            "attempt_count": attempt_count,
            "records_kept": len(recs_sorted),
            "first_attempt_at": min(fetched_ats) if fetched_ats else None,
            "last_attempt_at": max(fetched_ats) if fetched_ats else None,
            "latest": latest,
            "reason_kind": reason_kind,
            "state": state,
            "exhausted": exhausted,
            "history": [(r.get("fetched_at"), r.get("depth"), r.get("ok")) for r in recs_sorted],
            "records": recs_sorted,
        }
    return summary


def _url_index(records):
    """url -> そのURLに関わる全レコード(全rid・全dayを横断)のリスト。
    2026-09-03 Codex 3周目レビュー対応: URL→rid対応が後日変わった/消えたことを
    検出するために、グループ(rid単位)をまたいで同一URLのレコードを引けるようにする。"""
    idx = {}
    for rec in records:
        idx.setdefault(rec.get("url"), []).append(rec)
    return idx


def _parse_fetched_at(ts):
    """ISO8601('...Z'含む)をdatetimeにパースする。欠損/不正はNone
    （2026-09-03 4周目レビュー対応: '比較不能なら終端しない'を安全側の既定にする）。
    tz無し(naive)の文字列はUTCとみなしてaware化する。fetch_content.py の
    fetched_at は基本的に必ずUTC('...Z'終端)で書かれるが、テストデータ等で
    tzなし文字列が混じると naive/aware の比較で TypeError が起きるため、ここで
    一貫してaware(UTC)に統一する（2026-09-03 5周目レビュー指摘）。"""
    if not ts or not isinstance(ts, str):
        return None
    try:
        s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = datetime.datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _rid_changed_after(url_index, url, cand_rid, cand_fetched_at, cand_day):
    """候補(URL, cand_rid)の最新レコードより実時刻で新しい同URLレコードが存在し、
    その raindrop_id が **int かつ** 候補 rid と異なるなら True。
    True の場合、そのURLは記録時点でもう別rid に「奪われた」と判断し、候補から
    終端させる（2026-09-03 Codex 3周目レビュー指摘: これをしないと rid_mismatch は
    failed に数えるだけで候補グループ自体は毎晩残り続け、--limit の枠を同じ候補が
    消費し続けてしまう）。

    2026-09-03 Codex 4周目レビュー対応で以下の2点を修正:
    (1) rid 無し(unresolved)の後続レコードでは終端しない（int かつ不一致のときだけ
        True）。通常取得で一時的に unresolved になっただけの正当な候補を永久除外
        していたバグを修正。unresolved な後続の扱いは backfill_rid タグ付け
        （backfill.py 側）に委ねる。
    (2) 新旧判定は実時刻(fetched_at を datetime にパース)だけで行う。どちらかが
        欠損・不正なら「比較不能＝終端しない」（保守側）。_day はバックフィルが
        FACTS_DATE を過去日にできる（実時刻と一致しない）ため信頼しない。
        両方の fetched_at が欠損しているときだけ _day で代替判定する。"""
    cand_dt = _parse_fetched_at(cand_fetched_at)
    for rec in url_index.get(url, []):
        rec_rid = rec.get("raindrop_id")
        if not isinstance(rec_rid, int):
            continue
        if rec_rid == cand_rid:
            continue
        rec_dt = _parse_fetched_at(rec.get("fetched_at"))
        if cand_dt is not None and rec_dt is not None:
            is_newer = rec_dt > cand_dt
        elif cand_dt is None and rec_dt is None:
            rec_day = rec.get("_day") or ""
            c_day = cand_day or ""
            is_newer = rec_day > c_day
        else:
            # 比較不能＝終端しない(保守側)
            is_newer = False
        if is_newer:
            return True
    return False


def backfill_candidates(target_day, max_attempts=DEFAULT_MAX_ATTEMPTS):
    """rid持ち・open・非permanent・max_attempts未満・当日(target_day)未試行のグループを、
    last_attempt_at 昇順(Noneは最古扱いで先頭)で返す。新しい読み込みロジックは書かず、
    _load_all_records()/_build_groups() をそのまま使う（Task G-2）。
    戻り値: グループdictのリスト（_build_groups() が返す1グループぶんのdict。
    'exhausted_count' キーは含まない＝呼び出し側で別途数える）。"""
    records = _load_all_records()
    groups = _build_groups(records, max_attempts=max_attempts)
    url_index = _url_index(records)
    out = []
    for key, g in groups.items():
        if key[0] != "rid":
            continue
        # legacy救済(--include-legacy / INCLUDE_LEGACY)でrid付きグループキーになった
        # ケースを、グローバル状態(ledger.INCLUDE_LEGACY)の値に関係なく除外する。
        # 「記録時に raindrop_id を持っていた」、または「backfillが検証済みで
        # backfill_ridを付与した」ことを最新レコード自身で明示検査する
        # （2026-09-03 Codexレビュー指摘。_group_key の判定だけに乗ると、同一プロセス内
        # で INCLUDE_LEGACY が True にされていた場合に旧レコードを誤って対象化しうる）。
        if not _has_solid_rid(g["latest"]):
            continue
        # migrate_legacy_rid.py が付与した raindrop_id(rid_source=="legacy_migrated")は
        # 「記録時の事実」ではなく、後日 Raindrop API + reviews のカード照合で確定させた
        # 旧レコード。backfill.py の前提「対象母集団は rid を持つ**新規**レコードのみ。
        # rid 無しの旧レコードには一切触らない」を rid 付与後も守るため、rid グループの
        # 集計（ledger --summary 等）には含めたまま、backfill対象からだけ除外する
        # （2026-09-24 P1-1 ユーザー裁定: 回収対象にしない）。
        if _rid_source_of(g["latest"]) == "legacy_migrated":
            continue
        if g["state"] != "open":
            continue
        if g["reason_kind"] == "permanent":
            continue
        if any(r.get("_day") == target_day for r in g["records"]):
            continue
        if g["exhausted"]:
            continue
        latest = g["latest"]
        if _rid_changed_after(url_index, latest.get("url"), key[1],
                               latest.get("fetched_at"), latest.get("_day")):
            continue
        out.append(g)
    out.sort(key=lambda g: (g["last_attempt_at"] is not None, g["last_attempt_at"] or ""))
    return out


def _fmt_key(key):
    kind, val = key
    if kind == "rid":
        return "rid=%s" % val
    return "unresolved:%s" % val


def _print_group(g):
    key = g["key"]
    latest = g["latest"]
    print("キー: %s" % _fmt_key(key))
    print("state: %s" % g["state"])
    if g.get("exhausted"):
        print("exhausted: True (open だが試行回数上限に達しバックフィル対象から除外)")
    print("reason_kind: %s" % g["reason_kind"])
    print("attempt_count: %s (日別ログに残っているレコード数: %s)"
          % (g["attempt_count"], g["records_kept"]))
    print("first_attempt_at: %s" % g["first_attempt_at"])
    print("last_attempt_at: %s" % g["last_attempt_at"])
    print("最新レコード:")
    print("  url: %s" % latest.get("url"))
    print("  route: %s" % latest.get("route"))
    print("  ok: %s" % latest.get("ok"))
    print("  depth: %s" % latest.get("depth"))
    print("  missing: %s" % latest.get("missing"))
    if latest.get("video_reason"):
        code = latest["video_reason"]
        kind = _video_reason_kind(latest) or "不明"
        print("  video_reason: %s [%s]" % (code, kind))
    print("  reason: %s" % latest.get("reason"))
    print("history (fetched_at, depth, ok):")
    for h in g["history"]:
        print("  %s" % (h,))
    # 記録時にridが入っていないレコードが混ざっていたら、その旨を隠さない。
    legacy = [r for r in g["records"] if not isinstance(r.get("raindrop_id"), int)]
    if legacy:
        print("⚠️ このうち %d 件は記録時に raindrop_id を持たない旧レコードで、照会時に"
              % len(legacy))
        print("   captures.json で救済して結び付けたもの。captures.json は毎晩再生成される")
        print("   ため、後日の照会で結果が変わりうる（この結び付けは再現可能な事実ではない）。")


def cmd_rid(rid_str):
    try:
        rid = int(rid_str)
    except ValueError:
        print("エラー: rid は整数で指定してください: %r" % rid_str)
        return 1
    records = _load_all_records()
    groups = _build_groups(records)
    g = groups.get(("rid", rid))
    if not g:
        print("rid=%s の観測記録は fetch_facts/*.json 中に見つかりません。" % rid)
        return 1
    _print_group(g)
    return 0


def cmd_url(url):
    records = _load_all_records()
    groups = _build_groups(records)
    # そのurlを含むグループを探す(rid解決済みならrid側、未解決ならunresolved側)。
    # groups は latest レコードしか保持していないため、生レコードを再グルーピングして走査する。
    matched = []
    for key, recs in _regroup_for_url(records).items():
        for rec in recs:
            if rec.get("url") == url:
                matched.append(key)
                break
    if not matched:
        print("url=%s の観測記録は fetch_facts/*.json 中に見つかりません。" % url)
        return 1
    for key in matched:
        g = groups[key]
        _print_group(g)
        print()
    return 0


def _regroup_for_url(records):
    groups = {}
    for rec in records:
        key = _group_key(rec)
        groups.setdefault(key, []).append(rec)
    return groups


def cmd_summary():
    records = _load_all_records()
    groups = _build_groups(records)

    total_groups = len(groups)
    state_counts = {}
    reason_kind_counts = {}
    rid_source_counts = {}
    video_reason_counts = {}
    fail_reason_counts = {}
    legacy_unresolved_counts = {}
    unresolved_count = 0
    unknown_video_content_count = 0
    exhausted_count = 0
    rid_changed_count = 0
    url_index = _url_index(records)

    for key, g in groups.items():
        state_counts[g["state"]] = state_counts.get(g["state"], 0) + 1
        reason_kind_counts[g["reason_kind"]] = reason_kind_counts.get(g["reason_kind"], 0) + 1
        if g.get("exhausted"):
            exhausted_count += 1
        if key[0] == "unresolved":
            unresolved_count += 1
        if g["reason_kind"] == "unknown" and _is_unknown_video_content(g["latest"]):
            unknown_video_content_count += 1
        code = g["latest"].get("video_reason") or ""
        if code:
            video_reason_counts[code] = video_reason_counts.get(code, 0) + 1
        fcode = g["latest"].get("fail_reason") or ""
        if fcode:
            fail_reason_counts[fcode] = fail_reason_counts.get(fcode, 0) + 1
        # backfill_candidates() と同じ導出（2026-09-03 Codex 3周目レビュー指摘）:
        # open・rid持ち・非permanent・非exhausted のグループのうち、そのURLが後日
        # 別rid(または無rid)のレコードに「奪われて」いるものを別枠で数える。
        # backfill.py 側の candidates 抽出とは独立の集計(target_dayに依存しない)。
        if (key[0] == "rid" and _has_solid_rid(g["latest"])
                and g["state"] == "open" and g["reason_kind"] != "permanent"
                and not g["exhausted"]):
            latest = g["latest"]
            if _rid_changed_after(url_index, latest.get("url"), key[1],
                                   latest.get("fetched_at"), latest.get("_day")):
                rid_changed_count += 1

    # rid_source は「観測レコード単位」で集計する(グループ単位ではなく、日別ログの
    # レコードそれぞれがどう解決されたかを見たいため)。
    # 照会時に captures.json で救済できた旧レコードは legacy_<元source> として
    # 別枠で数える。「記録時に解決できた」と「後から救済した」は別の事実なので混ぜない。
    for rec in records:
        _, src = _effective_rid(rec)
        rid_source_counts[src] = rid_source_counts.get(src, 0) + 1
        # migrate_legacy_rid.py が付けた「解決できなかった理由」。raindrop_id を
        # 持たないまま残ったレコードのうち、既にAPI/カード照合を試みて理由が
        # 分かっているものだけがこのキーを持つ（2026-09-24 Task追加）。
        reason = rec.get("legacy_rid_unresolved")
        if isinstance(reason, str) and reason:
            legacy_unresolved_counts[reason] = legacy_unresolved_counts.get(reason, 0) + 1

    print("=== ledger --summary ===")
    print("総レコード数(fetch_facts/*.json): %d" % len(records))
    print("総グループ数: %d" % total_groups)
    print("  うち rid未解決(unresolved擬似キー)グループ数: %d" % unresolved_count)
    print()
    print("-- state 別件数 --")
    for k in ("resolved", "open", "permanent"):
        print("  %s: %d" % (k, state_counts.get(k, 0)))
    for k, v in state_counts.items():
        if k not in ("resolved", "open", "permanent"):
            print("  %s: %d" % (k, v))
    print("    うち open で exhausted（試行回数上限=%d 到達済み・backfillの対象外）: %d"
          % (DEFAULT_MAX_ATTEMPTS, exhausted_count))
    print("    うち open で rid_changed（URLが後日別rid/無ridのレコードに奪われ済み・"
          "backfillの対象外）: %d" % rid_changed_count)
    print()
    print("-- reason_kind 別件数(グループの最新レコード基準) --")
    for k in ("none", "permanent", "unknown"):
        print("  %s: %d" % (k, reason_kind_counts.get(k, 0)))
    for k, v in reason_kind_counts.items():
        if k not in ("none", "permanent", "unknown"):
            print("  %s: %d" % (k, v))
    print("  うち reason_kind==unknown で『X動画video_content(理由コード未記録の旧レコード)』: %d"
          % unknown_video_content_count)
    print()
    print("-- video_reason 別件数(動画理解を諦めた理由・グループの最新レコード基準) --")
    if video_reason_counts:
        for code, n in sorted(video_reason_counts.items(), key=lambda x: (-x[1], x[0])):
            kind = _VIDEO_REASON_KIND.get(code) or (
                "transient" if code.startswith("exception:") else "不明")
            print("  %-26s %3d  [%s]" % (code, n, kind))
    else:
        print("  (記録なし。2026-09-02 以前のレコードには video_reason が無い)")
    print()
    print("-- fail_reason 別件数(取得失敗の理由コード・グループの最新レコード基準) --")
    if fail_reason_counts:
        for code, n in sorted(fail_reason_counts.items(), key=lambda x: (-x[1], x[0])):
            kind = _fail_reason_kind({"fail_reason": code}) or "unknown"
            print("  %-26s %3d  [%s]" % (code, n, kind))
    else:
        print("  (記録なし。2026-09-03 以前のレコードには fail_reason が無い)")
    print()
    print("-- rid_source 別件数(レコード単位) --")
    known_rid_sources = ("exact", "normalized", "ambiguous", "unresolved", "no_captures",
                          "backfill", "legacy_migrated", "(missing)")
    for k in known_rid_sources:
        print("  %s: %d" % (k, rid_source_counts.get(k, 0)))
    for k, v in rid_source_counts.items():
        if k not in known_rid_sources:
            print("  %s: %d" % (k, v))
    # legacy_migrated は migrate_legacy_rid.py が Raindrop API + reviews のカード
    # data-rid を突き合わせて確定させた、記録時の事実に代わる恒久的な結果
    # （2026-09-24 Task追加）。--include-legacy の "legacy_<元source>"
    # （captures.json による都度の再解決。後日変わりうる）とは意味が違うので、
    # 下の再現性に関する警告からは除外する。
    runtime_legacy_sources = [k for k in rid_source_counts
                               if k.startswith("legacy_") and k != "legacy_migrated"]
    if runtime_legacy_sources:
        print()
        print("  ⚠️ legacy_<元source>（legacy_migrated を除く）は『記録時の事実』ではなく")
        print("     『照会時に captures.json で救済できた』という意味。captures.json は毎晩")
        print("     再生成されるので、同じ履歴でも後日の照会で結果が変わりうる（再現性が無い）。")
        print("     恒久的な事実として扱わないこと。raindrop_id が記録時に入っているレコード")
        print("     (exact/normalized)、または migrate_legacy_rid.py が確定させたレコード")
        print("     (legacy_migrated) だけが再現可能。")
    print()
    print("-- legacy_rid_unresolved 別件数(migrate_legacy_rid.py が解決を試みて")
    print("   確定できなかった理由。レコード単位) --")
    if legacy_unresolved_counts:
        for k in REASON_CODE_ORDER:
            if k in legacy_unresolved_counts:
                print("  %s: %d" % (k, legacy_unresolved_counts[k]))
        for k, v in legacy_unresolved_counts.items():
            if k not in REASON_CODE_ORDER:
                print("  %s: %d" % (k, v))
    else:
        print("  (無し)")
    return 0


def _usage():
    print(__doc__ if __doc__ else "")
    print("使い方:")
    print("  python3 ledger.py <rid>        # そのridの状態を表示")
    print("  python3 ledger.py --summary    # 全体集計を表示")
    print("  python3 ledger.py --url <url>  # URLで引く(ridが未解決の件を調べる用)")
    print()
    print("  --include-legacy を足すと、記録時に raindrop_id を持たない旧レコードも")
    print("  captures.json で rid を引き直して集計に混ぜる。ただしこの結び付けは")
    print("  captures.json の最新状態に依存し、後日変わりうる（再現可能な事実ではない）。")
    print("  既定ではオフで、記録時に確定した rid だけを答える。")


def main(argv):
    global INCLUDE_LEGACY
    if "--include-legacy" in argv:
        INCLUDE_LEGACY = True
        argv = [a for a in argv if a != "--include-legacy"]
    if not argv:
        _usage()
        return 0
    if argv[0] == "--summary":
        return cmd_summary()
    if argv[0] == "--url":
        if len(argv) < 2:
            print("エラー: --url には URL を指定してください")
            return 1
        return cmd_url(argv[1])
    return cmd_rid(argv[0])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
