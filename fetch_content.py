#!/usr/bin/env python3
# fetch_content.py — 保存URL → 中身（タイトル/本文/投稿者/日付）を取る統一モジュール
#
# 設計（capture-pipeline 機能A）: ドメインで振り分ける1モジュール。
#   x.com / twitter.com → 秘密があるときは Grok Bot、無ければ syndication endpoint（無料・無認証）
#   instagram.com       → og:meta を facebookexternalhit UA で取得（無料・無認証）
#   それ以外（ニュース等）→ 汎用Webリーダー（og/meta + 本文テキスト抽出）
# 依存は標準ライブラリのみ（urllib）＋オプション: youtube-transcript-api, google-genai
# （いずれもrequirements.txtに記載・クラウドRoutineではcloud_routine_prompt.mdの手順内で明示pip installする）。
# 未インストール/APIキー未設定でも他の取得は正常動作する（graceful degradation）。
# 各取得は失敗しても例外で落とさず ok=False を返す（完走優先）。
#
# 使い方:
#   python3 fetch_content.py <url> [<url> ...]   # 指定URLを取得してJSON表示
#   python3 fetch_content.py                     # 内蔵テストURLで動作確認

import sys, os, re, json, html, string, tempfile, time, threading, ipaddress, socket, http.client
import datetime, hashlib, io, shutil, subprocess
import urllib.request, urllib.error, urllib.parse

import groq_transcribe

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# youtube-transcript-api（オプション依存。requestsはその推移依存として同時にインストールされる）
try:
    import requests as _requests
    from youtube_transcript_api import YouTubeTranscriptApi as _YTApi
    _YT_TRANSCRIPT_AVAILABLE = True

    class _TimeoutSession(_requests.Session):
        """youtube-transcript-apiの内部HTTP通信に既定タイムアウトを強制するSession。
        素のrequests.Sessionはタイムアウト未指定だと応答がない限り無期限にハングしうり、
        無人ルーティーンが1件のリンク取得で丸ごと止まってしまう(Codex敵対的レビューで指摘)。"""
        def request(self, *args, **kwargs):
            kwargs.setdefault("timeout", 15)
            return super().request(*args, **kwargs)
except ImportError:
    _YT_TRANSCRIPT_AVAILABLE = False

# google-genai（オプション依存。X動画の音声+映像理解に使う。GEMINI_API_KEY環境変数も必要）
_GEMINI_IMPORT_ERROR = ""   # import 失敗の型とメッセージ（gemini_unavailable の原因切り分け用。キーは伏せる）
try:
    from google import genai as _genai
    _GEMINI_AVAILABLE = True
except Exception as _e:   # ImportError 以外（AttributeError等）でも fetch_content 自体は落とさない
    _GEMINI_AVAILABLE = False
    try:
        from check_deps import redact as _redact
        _GEMINI_IMPORT_ERROR = "%s:%s" % (type(_e).__name__, _redact(_e, 120))
    except Exception:   # 伏せ字関数が使えないなら、鍵を含みうる生メッセージは出さず型名だけ残す
        _GEMINI_IMPORT_ERROR = "%s:redact_unavailable" % type(_e).__name__
_GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
CRAWLER_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"


def _host_of(url):
    """URLからホスト名だけを取り出す(クエリ・パス・ポート番号・userinfoは除く、小文字化)。
    urllib.parse.urlsplit().hostname を使うこと。素朴な文字列分割(':'→'@'の順で区切る等)だと
    "https://good.com:80@evil.com/" のようなuserinfo構文で実際の接続先ホスト(evil.com)を
    誤判定し、SSRF対策のホスト許可リストを回避できてしまう(Codex敵対的レビューで指摘)。
    """
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        return ""
    return (host or "").lower()


def _host_matches(host, domain):
    """hostがdomain自身、またはそのサブドメインかを正しく判定する。
    単純な str.endswith(domain) だと "netflix.com".endswith("x.com") が True になる等、
    ドメイン境界を無視した誤判定(Codex敵対的レビューで指摘)が起きるため使わないこと。"""
    return host == domain or host.endswith("." + domain)


def _get(url, ua, timeout=12, max_bytes=600_000, deadline=None):
    """HTTP GET。(status, text) を返す。失敗は (None, "") 。
    deadline(monotonic)を渡すと、タイムアウトは min(既定値, 残り)、読み込み中も締切を見る
    (件単位の時間予算。少しずつ送る相手でソケットのタイムアウトをすり抜けて粘れない)。"""
    # Accept-Language は en 固定（IG/X のog/ラッパー文を英語に揃えてパースを安定させる。
    # 投稿本文・キャプションは投稿者の言語のまま返るので日本語は失われない）。
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"})
    try:
        if deadline is not None:
            rem = _remaining(deadline)
            if rem <= 0:
                return None, ""
            timeout = min(timeout, rem)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if deadline is None:
                raw = r.read(max_bytes)
            else:
                raw = _read_limited(r, max_bytes, deadline)[:max_bytes]
            return r.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return None, ""


def _http_fail_reason(prefix, st):
    """HTTPステータスから fail_reason コードを組み立てる（2026-09-03 Task 追加）。
    stがNone/0(通信自体が失敗し、ステータスが得られなかった)場合は "<prefix>_empty" を返す。
    それ以外は "<prefix>_http_<st>" を返す（404/410はledger.py側の _FAIL_REASON_KIND が
    前方一致でpermanentと分類する。ここでは恒久/一過性の判断はしない＝一次データに焼き付けない）。
    """
    if not st:
        return "%s_empty" % prefix
    return "%s_http_%s" % (prefix, st)


def _meta(htmltext, prop):
    """<meta property|name="prop" content="..."> を拾って unescape。"""
    m = re.search(r'<meta\s+(?:property|name)=["\']%s["\']\s+content=["\'](.*?)["\']' % re.escape(prop),
                  htmltext, re.I | re.S)
    if m:
        return html.unescape(m.group(1)).strip()
    return ""


def _expand_tco(url, deadline=None):
    """t.co URL を展開して最終 URL を返す。失敗は '' を返す。
    t.co はJSリダイレクトを使うため、HTMLからURLを抽出する。
    deadline を渡すとタイムアウトは min(8秒, 残り)。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        t = 8 if deadline is None else min(8, _remaining(deadline))
        if t <= 0:
            return ""
        with urllib.request.urlopen(req, timeout=t) as r:
            body = r.read(2000).decode("utf-8", "replace")
            # JS: location.replace("https://...")
            m = re.search(r'location\.replace\("(https?://[^"]+)"', body)
            if m:
                return m.group(1)
            # noscript: <META http-equiv="refresh" content="0;URL=https://...">
            m2 = re.search(r'content=["\']0;URL=(https?://[^"\']+)["\']', body, re.I)
            if m2:
                return m2.group(1)
            # HTTPリダイレクトで追えた場合
            if r.url != url:
                return r.url
        return ""
    except Exception:
        return ""


# ---------- X (Twitter) ----------
def _tweet_token(tid):
    digs = string.digits + string.ascii_lowercase
    x = (int(tid) / 1e15) * 3.141592653589793
    def b36(n):
        n = int(n)
        if n == 0: return "0"
        s = ""
        while n:
            n, r = divmod(n, 36); s = digs[r] + s
        return s
    frac, fs = x - int(x), ""
    for _ in range(12):
        frac *= 36; d = int(frac); fs += digs[d]; frac -= d
    return (b36(int(x)) + fs).replace("0", "").replace(".", "")


# X Articleへのリンクは `/i/article/<id>`(内部ID形式)と `/<username>/article/<id>`(著者名形式)の
# 両方が実在する(実測: 後者も200を返す)。プレフィックス問わず "/article/<数字>" にマッチさせるが、
# これはx.com/twitter.comドメイン限定で判定すること(ドメイン無制約だと一般ニュースサイトの
# よくあるURL構造 "/article/<数字>" まで誤ってX Article扱いしてしまう回帰があったため=要注意)。
_ARTICLE_PATH_RE = re.compile(r"/article/\d+")
_X_ARTICLE_HOSTS = ("x.com", "twitter.com")


def _is_x_article_url(url):
    """展開後のURLがX Article(x.com系ドメイン配下の/article/<id>)かどうかを判定する。"""
    host = _host_of(url)
    if not any(_host_matches(host, h) for h in _X_ARTICLE_HOSTS):
        return False
    return bool(_ARTICLE_PATH_RE.search(url))


def _fetch_x_article(tid, deadline=None):
    """X「Article」(長文記事)の本文を FxEmbed(旧FixTweet)の公開API経由で取得。無料・無認証。
    tid には Article内部ID(x.com/i/article/<ID>)ではなく、その記事を貼った**告知ツイート自体のstatus ID**
    を渡すこと(実測で両者は別の数値。Article内部IDをそのまま渡すと404になる)。
    api.fxtwitter.com はレート制限が緩く(1000req/min/IP)無認証で使えるが、非公式の埋め込み修正サービスの
    副産物APIであり、X側の仕様変更で予告なく壊れる可能性がある点は運用上留意する。
    """
    st, txt = _get("https://api.fxtwitter.com/i/status/%s" % tid, BROWSER_UA, deadline=deadline)
    if st != 200 or not txt.strip():
        return None
    try:
        d = json.loads(txt)
    except Exception:
        return None
    tweet = d.get("tweet") or d.get("status")
    article = (tweet or {}).get("article")
    if not article:
        return None
    lines = []
    for b in article.get("content", {}).get("blocks", []):
        t = (b.get("text") or "").strip()
        if not t:
            continue
        lines.append(("## " + t) if str(b.get("type", "")).startswith("header") else t)
    body = "\n".join(lines)
    if not body:
        return None
    return {"title": article.get("title", ""), "body": body[:20000]}


_VIDEO_MAX_BYTES = 100_000_000  # 100MB上限。Gemini Files APIは2GBまで対応しているが、
# 毎朝の無人ジョブの処理時間を抑えるための実務的な上限(実測: 51MBの動画が存在するため
# 従来の30MB上限は不十分だった)。上限超過・ダウンロード途中切断は理解を諦めて""を返す
# (不完全な動画をGeminiに渡すと、切れた部分だけを根拠にした要約が生成されうるため=禁止)。


class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """リダイレクト先ホストを許可リストに限定するHTTPRedirectHandler(SSRF対策)。
    信頼できない第三者(vxinstagram.com等)が返したURLを無条件にリダイレクト追従すると、
    任意ホストへの意図しないアクセス・データ持ち出しに悪用されうる(Codex敵対的レビューで指摘)。
    """
    def __init__(self, allowed_hosts):
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # ⚠️ スキームも見る（2026-09-20 Codex敵対的レビュー3周目指摘・SSRF）。ホスト名だけの
        # 照合だと、許可済みホスト自身が http:// へ3xxを返した場合に追従してしまい、
        # 動画本体を平文で取得することになる（入口=中継のLocationは既にhttps限定済みだが、
        # ここ=許可ホストからの後続リダイレクトには及んでいなかった）。
        scheme = urllib.parse.urlsplit(newurl).scheme.lower()
        if scheme != "https":
            raise urllib.error.URLError(
                "redirect to disallowed scheme: %s (%s)" % (scheme or "(empty)", newurl))
        host = _host_of(newurl)
        if not any(_host_matches(host, h) for h in self._allowed_hosts):
            raise urllib.error.URLError("redirect to disallowed host: %s" % host)
        return urllib.request.HTTPRedirectHandler.redirect_request(
            self, req, fp, code, msg, headers, newurl)


# Gemini無料枠切れ(429/RESOURCE_EXHAUSTED)の判定に使う型名・ステータス文字列。
# 小文字化して比較する(型名・属性値の大文字小文字表記はライブラリのバージョンや
# 経路によって揺れるため)。
_QUOTA_TYPE_NAMES = {"resourceexhausted", "toomanyrequests"}
_QUOTA_STATUS_VALUES = {"429", "resource_exhausted"}
_QUOTA_TEXT_MARKERS = ("resource_exhausted", "resourceexhausted", "too many requests")


def _is_quota_error(e):
    """例外が Gemini 無料枠切れ(429 / RESOURCE_EXHAUSTED)かどうかを判定する
    (2026-09-23 Codex 2周目レビュー P1 対応)。

    元の判定は `str(e)` に "429"・"RESOURCE_EXHAUSTED"・"quota" のどれかが
    含まれるかだけを見ていた。これだと次の2ケースを取りこぼす:
      - `ResourceExhausted("resource exhausted")` のように、型名は枠切れを
        表すがメッセージに "429" が出ない例外
      - `.code=429` を持つのにメッセージへ数字が出ない例外
        （google-genai の `errors.ClientError` 等）

    2026-09-23、インストール済み google-genai 2.8.0 の実ソースで確認した実物の形:
    `google.genai.errors.ClientError(code, response_json, response)` は
    `code`(int)・`status`(str, 例 "RESOURCE_EXHAUSTED")・`message`(str) を持つ。
    `google.api_core.exceptions.ResourceExhausted` / `TooManyRequests`
    （型名で判定する経路）も同梱環境に存在したが、どちらの import にも依存しない
    ——未インストールの環境でも動くよう、型名・属性はすべて `getattr` で
    防御的に読む（無ければ None として扱い、例外を投げない）。

    優先順位はどれも独立の OR 条件（1つでも真なら枠切れ扱い）:
      1. 型名が ResourceExhausted / TooManyRequests
      2. `code` / `status_code` / `status` 属性が 429 または "RESOURCE_EXHAUSTED"
      3. 型名・メッセージ・`status` に "resource_exhausted" / "resourceexhausted" /
         "too many requests" を含む（大文字小文字は区別しない）
      4. 既存の文字列判定（`str(e)` に "429"・"RESOURCE_EXHAUSTED"・"quota"）
    """
    name = type(e).__name__
    name_lower = name.lower()

    # 1. 型名そのもの
    if name_lower in _QUOTA_TYPE_NAMES:
        return True

    # 2. code / status_code / status 属性（google-genai の ClientError.code は int）
    for attr in ("code", "status_code", "status"):
        value = getattr(e, attr, None)
        if value is None:
            continue
        value_str = str(value).strip().lower()
        if value_str in _QUOTA_STATUS_VALUES:
            return True

    # 3. 型名・メッセージ・status のどこかにマーカー文字列
    haystack_parts = [name_lower, str(e).lower()]
    for attr in ("message", "status"):
        value = getattr(e, attr, None)
        if value:
            haystack_parts.append(str(value).lower())
    haystack = " ".join(haystack_parts)
    if any(marker in haystack for marker in _QUOTA_TEXT_MARKERS):
        return True

    # 4. 既存の文字列判定（後方互換。元の実装の大文字小文字の挙動も変えない）
    s = str(e)
    if "429" in s or "RESOURCE_EXHAUSTED" in s or "quota" in s.lower():
        return True

    return False


# *-latest は別名が入れ替わり、混んでいる側に当たりやすい（2026-09〜10 の ServerError の温床）。
# 安定版の ID に固定する。枠の広い lite を主、枠が別の flash を予備にする。
# 固定した ID はいつか使えなくなる（2.5 系は 2026-11-04〜12-23 に全件 404）。選ぶときは公式の
# https://ai.google.dev/gemini-api/docs/deprecations で終了日の発表が無いものを選び、実際に呼んで確かめる
# （一覧 API に載っていても 404 になる）。gemini-3.1-flash-lite は 2027-05-07 終了の発表があるので使わない。
_GEMINI_MODEL = "gemini-3.5-flash-lite"
_GEMINI_FALLBACK_MODEL = "gemini-3.6-flash"
_GEMINI_RETRY_JITTER = 5   # 秒。指数待ちに 0〜この値を足す（未指定だと SDK 既定の 1 秒）
_GENERATE_TIMEOUT_S = 75
_LINK_RESERVE_S = 60
_ITEM_BUDGET_S = 440   # 1件(fetch_x / リール)の締切。手順書の timeout 480 から余裕を引いた値
_MIN_CALL_S = 15       # 残りがこれ未満なら新しい Gemini 呼び出しを始めない
_PRIMARY_DOWN_SECONDS = 900          # 5xx・タイムアウトで落ちたとき
_PRIMARY_QUOTA_SECONDS = 6 * 3600     # 1日の枠(無料枠 20回/日/モデル)を使い切ったとき
_PRIMARY_DOWN_FILE = os.path.join(tempfile.gettempdir(), "katut_gemini_primary_down")
_last = {}   # 直近の _gemini_generate の記録(model / primary_skipped / primary_reason / fallback_reason)


class _DeadlineSkipped(Exception):
    """件単位の時間予算が足りず、その処理を始めなかった。"""


# 意味は1つだけ: その件で主と予備の両方を実際に呼び、両方とも 404 だった。ledger.py(試行に数えない)と
# backfill.py(残りを止める)が同じ文字列を見る(ledger.MODEL_GONE)。片方だけの 404・主を飛ばした回・
# 予備を試す時間が無かった回・Files API の 404 は、普通の失敗(exception:ClientError:404 など)のまま。
MODEL_GONE = "gemini_model_not_found"


class _ModelGone(Exception):
    """主と予備の両方が、この呼び出しで 404 を返した。"""


def _now():
    return time.monotonic()   # テストで差し替える


def _new_deadline():
    return _now() + _ITEM_BUDGET_S


def _remaining(deadline):
    return deadline - _now()


def _read_limited(r, max_bytes, deadline):
    """最大 max_bytes+1 バイトまで読む。チャンクごとに締切を見る(少しずつ送る相手で
    ソケットのタイムアウトをすり抜けて粘られないように)。"""
    buf = []
    total = 0
    while total <= max_bytes:
        if _remaining(deadline) <= 0:
            raise TimeoutError("item deadline exceeded while reading")
        chunk = r.read(min(65536, max_bytes + 1 - total))
        if not chunk:
            break
        buf.append(chunk)
        total += len(chunk)
    return b"".join(buf)


def _gemini_client(timeout_ms=90_000, attempts=1):
    """Gemini クライアント。動画・画像で共通。

    2026-09-20〜10-29 に動画の読み取りが X82・IG13 件 ServerError(503 high demand)・無応答で
    落ちた(再試行もタイムアウトも無く、切断まで約310秒待たされた)。
    attempts>1 のとき 5xx とタイムアウトだけ SDK が再試行する(初期5秒・指数・ジッタ)。429 は再試行しない
    (gemini_quota の判定に任せる)。
    shortcut: SDK が HttpRetryOptions を持たない古い版では再試行・タイムアウトなしで動く(落とさない)。
    jitter を知らない版では、再試行そのものは残す（TypeError で丸ごと落とさない）。
    """
    try:
        from google.genai import types
        fields = getattr(types.HttpRetryOptions, "model_fields", None)
        if fields is None:
            fields = getattr(types.HttpRetryOptions, "__annotations__", {})
        kwargs = dict(attempts=attempts, initial_delay=5, max_delay=60, exp_base=2,
                      http_status_codes=[500, 502, 503, 504])
        if "jitter" in fields:
            kwargs["jitter"] = _GEMINI_RETRY_JITTER
        opts = types.HttpOptions(
            timeout=int(timeout_ms),
            retry_options=types.HttpRetryOptions(**kwargs))
        return _genai.Client(api_key=_GEMINI_API_KEY, http_options=opts)
    except (ImportError, AttributeError, TypeError):
        return _genai.Client(api_key=_GEMINI_API_KEY)


def _http_status_of(e):
    """例外から HTTP ステータスを取り出す(e.code / e.status_code / e.response.status_code)。無ければ None。"""
    for get in (lambda: e.code, lambda: e.status_code, lambda: e.response.status_code):
        try:
            v = get()
        except Exception:
            continue
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    return None


# httpx / httpcore の一過性の例外(タイムアウト系・接続系・プロトコル切断)。HTTPStatusError などは含めない。
_TRANSIENT_NET_NAMES = {"TimeoutException", "NetworkError", "RemoteProtocolError"}


def _is_net_transient(e):
    if isinstance(e, (TimeoutError, ConnectionError)):
        return True
    return any(c.__module__.split(".")[0] in ("httpx", "httpcore") and c.__name__ in _TRANSIENT_NET_NAMES
               for c in type(e).__mro__)


def _is_transient_failure(e):
    """予備モデルに回してよい一過性の失敗か。ステータスが取れればそれで決める(5xx と 408 だけ)。
    429 と他の 4xx は別モデルでも同じなので回さない。ステータスが無い例外は、タイムアウト・接続系だけ。"""
    st = _http_status_of(e)
    if st is not None:
        return st >= 500 or st == 408
    return _is_net_transient(e)


def _is_timeout_or_5xx(e):
    """主モデルの『死んでいる印』を付けてよい失敗か。接続断(RemoteProtocolError 等)1回では付けない。"""
    st = _http_status_of(e)
    if st is not None:
        return st >= 500
    return isinstance(e, TimeoutError) or any(
        c.__module__.split(".")[0] in ("httpx", "httpcore") and c.__name__ == "TimeoutException"
        for c in type(e).__mro__)


def _read_marker():
    """印ファイル "<期限epoch> <理由>" を読む。有効なら (True, 理由)、無効・壊れ・無しなら (False, "")。"""
    try:
        with open(_PRIMARY_DOWN_FILE, encoding="utf-8") as f:
            parts = f.read().split(None, 1)
        if time.time() < float(parts[0]):
            return True, (parts[1].strip() if len(parts) > 1 else "") or "legacy_marker"
    except Exception:
        pass
    return False, ""


def _primary_down():
    """主モデルを飛ばす印が有効か(プロセスをまたぐ)。読めなければ無効扱い。"""
    return _read_marker()[0]


def _mark_primary_down(seconds=None, reason=""):
    try:
        with open(_PRIMARY_DOWN_FILE, "w", encoding="utf-8") as f:
            f.write("%s %s" % (time.time() + (seconds or _PRIMARY_DOWN_SECONDS), reason or "unavailable"))
    except Exception:
        pass   # 印が書けなくても続ける


def _gemini_generate(contents, deadline=None):
    """generate_content。主モデルは1回75秒(残りが短ければ短縮)・最大2回(SDK再試行)。
    一過性の失敗(_is_transient_failure)で駄目なら予備モデル(lite)で1回。
    主の 429 は1日の枠切れ(無料枠 20回/日/モデル。枠はモデルごとなので予備は別枠)として予備を1回試し、
    6時間の印を付ける(PerMinute と書かれていれば印なし)。予備も 429 なら gemini_quota。
    主の 404(モデルが使えない)も、廃止はモデルごとなので予備を1回試す。すぐ返るので主を飛ばす印は
    付けない。予備も 404 なら _ModelGone(gemini_model_not_found)。
    それ以外の 4xx は予備に回さず投げる。
    主が5xx・タイムアウトで2回駄目だったら 15分間、後続の呼び出しは主を飛ばして予備から始める(印ファイル)。
    残りが _MIN_CALL_S 未満なら呼び出しを始めず _DeadlineSkipped。
    最悪: 主 2x75+6 + 予備 75 だが、各呼び出しのタイムアウトは残り時間で頭打ち。
    投げる例外は主モデルのもの(主を飛ばしたときは予備のもの)。"""
    global _last
    if deadline is None:
        deadline = _new_deadline()
    _last = {"model": "", "primary_skipped": False, "primary_reason": "", "fallback_reason": ""}
    primary_err = None
    down, why = _read_marker()
    if down:
        _last["primary_skipped"] = True
        _last["primary_reason"] = why
    else:
        rem = _remaining(deadline)
        if rem < _MIN_CALL_S:
            raise _DeadlineSkipped()
        attempts = 2 if rem >= 2 * _GENERATE_TIMEOUT_S + 10 else 1
        c1 = _gemini_client(min(_GENERATE_TIMEOUT_S, rem) * 1000, attempts)   # 変数で保持(捨てると接続が閉じる)
        try:
            resp = c1.models.generate_content(model=_GEMINI_MODEL, contents=contents)
            _last["model"] = _GEMINI_MODEL
            return resp
        except Exception as e:
            gone = _http_status_of(e) == 404
            quota = not gone and _is_quota_error(e)
            if not gone and not quota and not _is_transient_failure(e):
                raise
            primary_err = e
            _last["primary_reason"] = _exception_reason(e)
            if gone:
                print("::warning::Gemini model %s returned 404 (not available)" % _GEMINI_MODEL, file=sys.stderr)
            elif quota:
                # 表記ゆれ(per minute / per_minute / perminute)を吸収してから判定する
                if "perminute" not in re.sub(r"[^a-z]", "", str(e).lower()):
                    _mark_primary_down(_PRIMARY_QUOTA_SECONDS, _last["primary_reason"])
            elif attempts == 2 and _is_timeout_or_5xx(e):
                _mark_primary_down(reason=_last["primary_reason"])
    rem = _remaining(deadline)
    if rem < _MIN_CALL_S:
        raise primary_err or _DeadlineSkipped()
    c2 = _gemini_client(min(_GENERATE_TIMEOUT_S, rem) * 1000, 1)
    try:
        resp = c2.models.generate_content(model=_GEMINI_FALLBACK_MODEL, contents=contents)
    except Exception as e2:
        primary_gone = primary_err is not None and _http_status_of(primary_err) == 404
        if _http_status_of(e2) == 404:
            _last["fallback_reason"] = _exception_reason(e2)
            print("::warning::Gemini model %s returned 404 (not available)" % _GEMINI_FALLBACK_MODEL, file=sys.stderr)
            if primary_gone:
                raise _ModelGone()
            raise primary_err or e2   # 主は混雑・枠切れ。主を飛ばした回は予備の 404 をそのまま
        _last["fallback_reason"] = "gemini_quota" if _is_quota_error(e2) else _exception_reason(e2)
        if _is_quota_error(e2) or primary_err is None or _is_quota_error(primary_err) or primary_gone:
            raise   # 予備の失敗をそのまま(主が429なら、主の429ではなく予備の失敗が最新の事実)
        raise primary_err
    _last["model"] = _GEMINI_FALLBACK_MODEL
    return resp


def _gemini_meta(prev=None):
    """直近の generate の記録を result に載せる形にする(動画・画像の両方がある件は先に出た非空を残す)。"""
    cur = {"primary_skipped": bool(_last.get("primary_skipped")),
           "primary_reason": _last.get("primary_reason", ""),
           "fallback_reason": _last.get("fallback_reason", "")}
    if not prev:
        return cur
    return {"primary_skipped": prev["primary_skipped"] or cur["primary_skipped"],
            "primary_reason": prev["primary_reason"] or cur["primary_reason"],
            "fallback_reason": prev["fallback_reason"] or cur["fallback_reason"]}


def _exception_reason(e):
    """例外 → 理由コード "exception:<型名>[:<HTTPステータス>]"。ledger.py は前方一致で transient 扱い。"""
    if isinstance(e, _DeadlineSkipped):
        return "deadline_skipped"
    if isinstance(e, _ModelGone):
        return MODEL_GONE
    code = getattr(e, "code", None)
    suffix = ":%d" % code if isinstance(code, int) and not isinstance(code, bool) else ""
    return "exception:" + type(e).__name__[:40] + suffix


# 直近の動画ダウンロードで得た書き起こし。fetch_x / fetch_instagram が読んでから捨てる。
# 本文は facts に載せない（_facts はホワイトリスト）。
_aux = {"transcript": None, "download": None}


def _reset_aux():
    _aux["transcript"] = None
    _aux["download"] = None


def _isolate_aux(fn):
    """入れ子の取得（引用先の fetch_x / Instagram）が、外側の書き起こし記録を消さない。"""
    def wrap(*a, **k):
        saved = {"transcript": _aux.get("transcript"), "download": _aux.get("download")}
        _reset_aux()
        try:
            return fn(*a, **k)
        finally:
            _aux["transcript"] = saved.get("transcript")
            _aux["download"] = saved.get("download")
    wrap.__name__ = getattr(fn, "__name__", "wrap")
    wrap.__doc__ = getattr(fn, "__doc__", None)
    return wrap


def _note_download(status, reason=""):
    prev = _aux.get("download")
    # 引用動画の失敗で、先に成功した本体のダウンロード記録を消さない。
    if prev and prev.get("status") == "ok" and status != "ok":
        return
    _aux["download"] = {"status": status, "reason": reason}


def _note_transcript(tr):
    if not isinstance(tr, dict):
        return
    prev = _aux.get("transcript")
    if prev and prev.get("ok"):
        return
    if prev and not tr.get("ok"):
        return
    _aux["transcript"] = tr


def _transcribe_local(path, deadline):
    try:
        tr = groq_transcribe.transcribe_file(path, deadline=deadline)
    except Exception as e:
        tr = {"ok": False, "reason": "exception:%s" % type(e).__name__,
              "text": "", "flagged": 0, "duration_s": 0}
    _note_transcript(tr)
    return tr


def _classify_video_payload(content_type, data):
    """"" なら動画として Gemini に渡してよい。そうでなければ "bad_content_type"。

    CDN は mp4 を application/octet-stream で返すことがある（bad_content_type の主因）。
    マジックが ftyp / WebM なら受け入れる。逆に Content-Type が video/* でも
    中身が HTML・JSON・HLS・画像なら拒否する（ログイン壁を動画として渡さない）。
    """
    ctype = (content_type or "").split(";")[0].strip().lower()
    blob = data or b""
    head = blob[:64].lstrip()
    if head.startswith((b"<", b"{", b"[")) or blob.startswith(
            (b"<!DOCTYPE", b"<!doctype", b"#EXTM3U", b"#EXT", b"GIF87", b"GIF89",
             b"\x89PNG", b"\xff\xd8\xff")):
        return "bad_content_type"
    if ctype.startswith("video/"):
        return "" if blob else "bad_content_type"
    container = (len(blob) >= 12 and blob[4:8] == b"ftyp") or blob.startswith(b"\x1a\x45\xdf\xa3")
    octet = ctype in ("", "application/octet-stream", "binary/octet-stream",
                      "application/octetstream", "application/mp4", "application/binary")
    if container and (octet or ctype.startswith("application/")):
        if ctype.startswith("text/") or ctype in ("application/json", "application/xml"):
            return "bad_content_type"
        return ""
    return "bad_content_type"


# 公開カードには要約の先頭 VIDEO_SUMMARY_MAX 字だけが載るので、最初の1文を中身にさせる
# （2026-12-23 の実測で「画像は1枚のみのため逐語で説明します。」だけが保存された）。
_LEAD_FIRST = ("最初の1文は、何が写っていて何を伝えているかの要点を80字以内で書くこと。"
               "「以下の通りです」「説明します」のような前置きや、依頼への返事は書かない。")


def _upload_and_describe(tmp_path, max_chars, deadline):
    """ローカルの動画を Gemini Files API へ上げて日本語要約を返す。URL は渡さない。"""
    up_rem = _remaining(deadline) - _MIN_CALL_S
    if up_rem < _MIN_CALL_S:
        return "", "deadline_skipped"
    client = _gemini_client(min(90, up_rem) * 1000)   # upload 用: 90秒・再試行なし
    uploaded = client.files.upload(file=tmp_path)
    waited = 0
    while getattr(uploaded.state, "name", "") == "PROCESSING" and waited < 100 \
            and _remaining(deadline) > 2 * _MIN_CALL_S + 4:
        time.sleep(4)
        waited += 4
        getter = _gemini_client(min(20, _remaining(deadline) - _MIN_CALL_S) * 1000)
        uploaded = getter.files.get(name=uploaded.name)
    if getattr(uploaded.state, "name", "") != "ACTIVE":
        return "", "gemini_timeout"
    resp = _gemini_generate(
        [uploaded, "この動画に映っている内容と、話されている・聞こえる音声の内容を、日本語で具体的に要約して。" + _LEAD_FIRST],
        deadline)
    out = (resp.text or "").strip()[:max_chars]
    # 前置きしか無い応答は、読めなかったのと同じに扱う（成功にすると取り直しに戻らない）
    return (out, "") if clean_video_summary(out) else ("", "gemini_empty_response")


def _gemini_understand_local(path, deadline=None, max_chars=4000):
    """既に手元にある動画ファイル。書き起こしてから Files API で理解する。ファイルは消さない。"""
    if deadline is None:
        deadline = _new_deadline()
    if not path or not os.path.isfile(path):
        _note_download("fail", "missing_file")
        return "", "truncated_download"
    _note_download("ok", "local")
    _transcribe_local(path, deadline)
    if not _GEMINI_AVAILABLE or not _GEMINI_API_KEY:
        return "", "gemini_unavailable"
    try:
        return _upload_and_describe(path, max_chars, deadline)
    except Exception as e:
        if _is_quota_error(e):
            return "", "gemini_quota"
        return "", _exception_reason(e)


def _gemini_video_understanding(video_url, max_chars=4000, allowed_hosts=None, deadline=None):
    """動画(mp4)をダウンロードし、Gemini API(無料枠)で映像+音声の内容を理解して
    日本語要約を返す。X動画・Instagram Reels等、動画の実体URLが手に入るケースで共用する。
    GEMINI_API_KEY未設定/google-genai未インストール/失敗時は "" を返す(graceful degradation。
    その場合カード生成はタイトル・キャプションのみで続行する＝完走優先)。

    戻り値: (要約テキスト, 理由コード)。成功時の理由コードは ""。
    ⚠️ 2026-09-02以前は全ての失敗が同じ "" に潰れており、恒久的に取れないもの(許可外ホスト・
    サイズ超過)と一過性の失敗(タイムアウト・切断・例外)が区別できなかった。その結果 Task G-2 の
    滞留判定が「恒久失敗を毎晩叩き続ける」か「一過性を諦める」の二択になっていた。
    **どの経路で諦めたかは事実なので残す。** 恒久/一過性の分類はここでは決めず、
    照会側(ledger.py)が理由コードから導出する(導出ラベルを一次データに焼き付けない)。

    allowed_hosts: 指定した場合、開始URL・リダイレクト先ともにこのホスト(サブドメイン含む)
    以外は拒否する(SSRF対策)。信頼できない第三者サービス経由で得たURL(Instagram Reels等)を
    渡す場合は必ず指定すること。Xのように取得元が最初から信頼できるドメインの場合は省略可。
    """
    if not _GEMINI_AVAILABLE or not _GEMINI_API_KEY:
        return "", "gemini_unavailable"
    if allowed_hosts is not None:
        # ⚠️ スキームも見る（2026-09-20 Codex敵対的レビュー3周目指摘・SSRF）。開始URLが
        # 許可済みホストの http:// だった場合、ホスト照合だけでは通ってしまい平文で
        # 動画本体を取得することになる。理由コードは新設せず、host_not_allowed を流用する
        # （「想定外」という意味では同じ範疇であり、新規コードは増やさない方針）。
        if urllib.parse.urlsplit(video_url).scheme.lower() != "https":
            return "", "host_not_allowed"
        if not any(_host_matches(_host_of(video_url), h) for h in allowed_hosts):
            # 開始URL自体が想定外のホスト。安全側に倒して理解を諦める
            return "", "host_not_allowed"
    tmp_path = None
    if deadline is None:
        deadline = _new_deadline()
    try:
        # 件単位の締切(_ITEM_BUDGET_S)。各呼び出しのタイムアウトは min(既定値, 残り時間)。
        if _remaining(deadline) < 2 * _MIN_CALL_S:
            _note_download("skipped", "deadline_skipped")
            return "", "deadline_skipped"
        dl_timeout = min(60, _remaining(deadline) - _MIN_CALL_S)
        req = urllib.request.Request(video_url, headers={"User-Agent": BROWSER_UA})
        if allowed_hosts is not None:
            opener = urllib.request.build_opener(_AllowlistRedirectHandler(allowed_hosts))
            cm = opener.open(req, timeout=dl_timeout)
        else:
            cm = urllib.request.urlopen(req, timeout=dl_timeout)
        with cm as r:
            content_type = r.headers.get("Content-Type", "")
            content_length = r.headers.get("Content-Length")
            # 先頭だけ見て HTML/画像なら本体を最後まで取らない。octet-stream の mp4 は通す。
            first = r.read(65536)
            if not isinstance(first, bytes):
                first = b""
            if _classify_video_payload(content_type, first):
                _note_download("fail", "bad_content_type")
                return "", "bad_content_type"
            rest_cap = _VIDEO_MAX_BYTES - len(first)
            rest = _read_limited(r, rest_cap, deadline) if rest_cap > 0 else b""
            data = first + rest
        verdict = _classify_video_payload(content_type, data)
        if verdict:
            _note_download("fail", verdict)
            return "", verdict
        if len(data) > _VIDEO_MAX_BYTES:
            # 上限超過。不完全データをGeminiに渡さない
            _note_download("fail", "too_large")
            return "", "too_large"
        if content_length is not None:
            try:
                if int(content_length) != len(data):
                    # 途中で切断された(接続断等)。不完全データをGeminiに渡さない
                    _note_download("fail", "truncated_download")
                    return "", "truncated_download"
            except ValueError:
                pass
        fd, tmp_path = tempfile.mkstemp(suffix=".mp4")
        with os.fdopen(fd, "wb") as f:
            f.write(data)

        # URL は Gemini に渡さない。手元のファイルを Files API で上げる。
        _note_download("ok", "")
        _transcribe_local(tmp_path, deadline)
        return _upload_and_describe(tmp_path, max_chars, deadline)
    except Exception as e:
        # 無料枠切れ(429)・ネットワーク断・API仕様変更が全部ここに来る。
        # 枠切れは翌日には戻るので一過性側だが、区別できるよう例外の型名だけ残す。
        # 判定は _is_quota_error() に一本化（型名・code/status属性・メッセージ文字列
        # のどれからでも判定できる。2026-09-23 Codex 2周目レビュー P1 対応）。
        if _is_quota_error(e):
            return "", "gemini_quota"
        return "", _exception_reason(e)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


_IMAGE_MAX_BYTES = 10_000_000          # 1枚あたり。Xの large は通常 数百KB〜数MB
_IMAGE_TOTAL_MAX_BYTES = 15_000_000    # 1投稿の合計
_IMAGE_TIMEOUT_S = 20                  # 1枚あたりのダウンロード
_IMAGE_ALLOWED_HOSTS = ("twimg.com",)  # X の画像 CDN(pbs.twimg.com)。リダイレクト先も同じ条件


def _download_image(url, deadline, total_so_far, allowed_hosts=None):
    """画像1枚。戻り値 (Part用の (bytes, mime), "") か (None, 失敗理由)。
    https かつ許可ホスト配下だけ許可(リダイレクト先も)。外れたら host_not_allowed。
    既定は twimg.com。Instagram のカルーセルは fbcdn / cdninstagram を渡す。"""
    hosts = allowed_hosts or _IMAGE_ALLOWED_HOSTS
    if urllib.parse.urlsplit(url).scheme.lower() != "https" or \
            not any(_host_matches(_host_of(url), h) for h in hosts):
        return None, "host_not_allowed"
    rem = _remaining(deadline) - _MIN_CALL_S   # generate の分を残す
    if rem < 3:
        return None, "deadline_skipped"
    cap = min(_IMAGE_MAX_BYTES, _IMAGE_TOTAL_MAX_BYTES - total_so_far)
    try:
        opener = urllib.request.build_opener(_AllowlistRedirectHandler(hosts))
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with opener.open(req, timeout=min(_IMAGE_TIMEOUT_S, rem)) as r:
            ctype = r.headers.get("Content-Type", "").split(";")[0].strip()
            data = _read_limited(r, cap, deadline)
    except urllib.error.URLError as e:
        if "disallowed" in str(getattr(e, "reason", e)):
            return None, "host_not_allowed"
        return None, "image_download_failed"
    except Exception:
        return None, "image_download_failed"
    if len(data) > cap:
        return None, "too_large"
    if not ctype.startswith("image/") or not data:
        return None, "image_download_failed"
    return (data, ctype), ""


def _gemini_image_understanding(photo_urls, max_chars=4000, deadline=None, allowed_hosts=None,
                                instruction=None):
    """画像(複数)をダウンロードし、1回の generate_content にまとめて inline で渡して日本語で読み取る。
    戻り値は (要約, 理由コード)。全部読めたときだけ理由コードは ""。一部の画像だけ取れたときは
    読めた分の要約と "partial_download"(呼び出し側は image_content を missing に残す)。
    1枚も取れなければ ("", 最初の失敗理由)。キー無し/SDK無しは ("", "gemini_unavailable")。
    photo_urls の順がカルーセルの順。並べ替えない。"""
    if not _GEMINI_AVAILABLE or not _GEMINI_API_KEY:
        return "", "gemini_unavailable"
    if deadline is None:
        deadline = _new_deadline()
    try:
        from google.genai import types
        parts, failures, total = [], [], 0
        for u in photo_urls:
            got, why = _download_image(u, deadline, total, allowed_hosts)
            if got:
                parts.append(types.Part.from_bytes(data=got[0], mime_type=got[1]))
                total += len(got[0])
            else:
                failures.append(why)
        if not parts:
            return "", failures[0] if failures else "image_download_failed"
        prompt = instruction or (
            "これらは1つのSNS投稿に添付された画像です。添付順（1枚目から）を崩さず、"
            "各画像の内容を日本語で具体的に説明して。"
            "画像に写っている文字・図表の数字は逐語で書き写して。")
        resp = _gemini_generate(parts + [prompt + _LEAD_FIRST], deadline)
        out = (resp.text or "").strip()[:max_chars]
        if not clean_video_summary(out):   # 空か、前置きしか無い
            return "", "gemini_empty_response"
        return out, ("partial_download" if failures else "")
    except Exception as e:
        if _is_quota_error(e):
            return "", "gemini_quota"
        return "", _exception_reason(e)


def _fetch_x_embedded_link_inner(expanded, timeout=45):
    """_fetch_x_embedded_link() の実処理本体(タイムアウトガードの内側で動く)。"""
    host = _host_of(expanded)
    try:
        if _host_matches(host, "youtube.com") or _host_matches(host, "youtu.be"):
            r = fetch_youtube(expanded)
            label = "リンク先動画の内容"
        elif _host_matches(host, "instagram.com"):
            r = fetch_instagram(expanded)
            label = "リンク先Instagram投稿"
        elif _host_matches(host, "threads.com") or _host_matches(host, "threads.net"):
            r = fetch_threads(expanded)
            label = "リンク先Threads投稿"
        elif _host_matches(host, "x.com") or _host_matches(host, "twitter.com"):
            # 引用ツイート等。無限再帰防止のためfollow_links=Falseで1階層のみ辿る。
            # understand_video=False: 目的はテキスト本文の補完であり、動画Gemini理解
            # (最大100秒超)まで行うと外側45秒タイムアウトでテキストごと失われるため省略する。
            # 外側は timeout 秒で打ち切る。fetch_x の締切もそれに合わせ、最大90秒の
            # x_grokbot 待ちを始めない（始まると引用本文ごと失われ、枠も使う）。
            r = fetch_x(expanded, follow_links=False, understand_video=False,
                        deadline=_now() + max(1, timeout - 5), _quote=True)
            label = "引用元投稿の内容"
        else:
            r = fetch_web(expanded)
            label = "記事本文"
    except Exception:
        return None
    if r and r.get("ok") and r.get("text"):
        return {"label": label, "title": r.get("title", ""), "text": r["text"]}
    return None


def _fetch_x_embedded_link(expanded, timeout=45):
    """t.co展開後のURL(X Articleではない)を、ホストに応じた専用フェッチャーに振り分ける。
    YouTube/Instagram/Threads/X(引用ツイート等)はそれぞれの専用取得関数に委譲し、
    それ以外は従来通り汎用Webリーダー(fetch_web)を使う。
    戻り値: {"label":str, "title":str, "text":str} または None(取得失敗/中身が空/timeout)。

    デーモンスレッド+timeout付きjoinで一連の処理(oEmbed取得・字幕取得・OGメタ取得等の
    複数ステップ全て)を1つの壁時計上限で打ち切る(個々の_get()呼び出しのソケットタイムアウト
    だけでは、応答がちびちび届き続けるサーバー相手に総所要時間を保証できないため。
    Codex敵対的レビューで指摘)。
    タイムアウトしたスレッドは終了させず放置する(join(timeout=)はキャンセルではなく
    待機の打ち切りのため)。daemon=Trueなのでプロセス終了はブロックしないが、リンク先が
    悪意的に応答を止め続けた場合は該当プロセスの生存中はスレッドが残る。1回のRoutine実行は
    最大20件程度のURLをバッチ処理して都度プロセスが終了する運用のため、蓄積は当該バッチの
    件数分に限定される(サーバープロセスとして常駐し続ける使い方はしていない)。
    """
    result = {}

    def _run():
        r = _fetch_x_embedded_link_inner(expanded, timeout=timeout)
        if r:
            result["value"] = r

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=timeout)
    return result.get("value")


_X_VIDEO_HOSTS = ("twimg.com",)


def _append_untrusted(text, label, body, source):
    """理解結果・書き起こしを区切りで包む。本文の先頭は変えない（テストと表示順のため）。"""
    body = (body or "").strip()
    if not body:
        return text
    return text + "\n<<<UNTRUSTED source=%s>>>\n\n%s: %s\n<<<END UNTRUSTED>>>" % (source, label, body)


def _x_media_parts(media_details):
    """mediaDetails から (photos, video_url, has_video)。写真は並び順のまま。動画は最初の1本。
    video_url が "" のときは動画はあるが mp4 が無い。None は動画なし。"""
    photos = []
    video_url = None
    has_video = False
    for md in media_details or []:
        if not isinstance(md, dict):
            continue
        if md.get("type") == "photo":
            base = md.get("media_url_https") or ""
            if base:
                parts = urllib.parse.urlsplit(base)
                q = dict(urllib.parse.parse_qsl(parts.query))
                q["format"] = "jpg"
                q["name"] = "large"
                photos.append(urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q))))
        elif md.get("type") == "video" and not has_video:
            has_video = True
            info = md.get("video_info") if isinstance(md.get("video_info"), dict) else {}
            variants = info.get("variants") or []
            mp4s = [v for v in variants if isinstance(v, dict)
                    and v.get("content_type") == "video/mp4" and v.get("url")]
            video_url = min(mp4s, key=lambda v: v.get("bitrate") or 0)["url"] if mp4s else ""
    return photos, video_url, has_video


def _quote_media_details(q):
    """fxtwitter の media / vxtwitter の media_extended を mediaDetails にする。"""
    md = []
    media = q.get("media") if isinstance(q.get("media"), dict) else {}
    for p in media.get("photos") or []:
        if isinstance(p, dict) and _str(p.get("url")):
            md.append({"type": "photo", "media_url_https": p["url"]})
    for v in media.get("videos") or []:
        if not isinstance(v, dict):
            continue
        variants = [x for x in v.get("variants") or [] if isinstance(x, dict) and _str(x.get("url"))]
        if not variants and _str(v.get("url")):
            variants = [{"content_type": "video/mp4", "bitrate": 0, "url": v["url"]}]
        if variants:
            md.append({"type": "video", "media_url_https": _str(v.get("thumbnail_url")),
                       "video_info": {"variants": variants}})
    for m in q.get("media_extended") or []:
        if not isinstance(m, dict):
            continue
        if m.get("type") == "image" and _str(m.get("url")):
            md.append({"type": "photo", "media_url_https": m["url"]})
        elif m.get("type") in ("video", "gif") and _str(m.get("url")):
            md.append({"type": "video", "media_url_https": _str(m.get("thumbnail_url")),
                       "video_info": {"variants": [{"content_type": "video/mp4", "bitrate": 0, "url": m["url"]}]}})
    return md


def _normalize_quote(q):
    """syndication / fxtwitter / vxtwitter の引用を {author, handle, text, mediaDetails} にする。"""
    if not isinstance(q, dict):
        return None
    user = q.get("user") if isinstance(q.get("user"), dict) else {}
    author = q.get("author") if isinstance(q.get("author"), dict) else {}
    handle = _str(user.get("screen_name")) or _str(author.get("screen_name")) or _str(q.get("user_screen_name"))
    name = _str(user.get("name")) or _str(author.get("name")) or _str(q.get("user_name"))
    if isinstance(q.get("mediaDetails"), list):
        md = q.get("mediaDetails")
    else:
        md = _quote_media_details(q)
    text = _str(q.get("text"))
    if not text and not md:
        return None
    return {"author": name, "handle": handle, "text": text, "mediaDetails": md or []}


def _quote_who(quote):
    handle = (quote or {}).get("handle") or ""
    return ("@%s" % handle) if handle else "投稿"


def _chain_tweet(url):
    """syndication が失敗した投稿を fetch-chain（fxtwitter → vxtwitter・名乗りは偽らない）で取り直し、
    syndication と同じ形の dict にそろえて返す。取れなければ (None, 試した手段の要約)。
    x_grokbot は fetch_x が先に試し終えているので、ここではもう呼ばない（二重の待ちと枠の消費を避ける）。
    2026-10-30 追加（[[2026-10-30-sns-fetch-via-fetch-chain]]）。普段の経路（syndication で取れたとき）は通らない。"""
    try:
        return _chain_tweet_inner(url)
    except Exception as e:   # fetch-chain 自体・想定外の形の応答で壊れても夜間ランは止めない（従来の失敗に戻すだけ）
        return None, "error:%s" % type(e).__name__


def _iso_from_epoch(sec):
    """syndication の created_at と同じ形（2026-10-01T00:00:00.000Z）。読めなければ ""（後段は日付不明として扱う）。"""
    try:
        return datetime.datetime.fromtimestamp(int(sec), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _str(v):
    return v if isinstance(v, str) else ""


_TCO_RE = re.compile(r"https://t\.co/[A-Za-z0-9]+")


def _non_article_tco(raw_text, quoted):
    """fxtwitter の raw_text.facets から、辿らなくてよい t.co を集める。
    投稿自身の写真・動画（中身は media で取れている）と、中身を取れた引用元へのリンク。
    外の記事と同じに辿ると、読めずに article_body の欠けが誤って付き、無駄な取り直しになる（2026-12-25）。
    引用元が X Article のときは本文が別に要るので外さない。形が想定外なら何も外さない（従来どおり辿る）。"""
    facets = raw_text.get("facets")
    qid = ""
    if isinstance(quoted, dict) and not quoted.get("article") and _normalize_quote(quoted):
        qid = str(quoted.get("id") or "")
    out = set()
    for f in facets if isinstance(facets, list) else []:
        if not isinstance(f, dict):
            continue
        m = _TCO_RE.match(_str(f.get("original")))
        if not m:
            continue
        st = re.search(r"/status/(\d+)", _str(f.get("replacement")))
        if f.get("type") == "media" or (f.get("type") == "url" and qid and st and st.group(1) == qid):
            out.add(m.group(0))
    return out


def _chain_tweet_inner(url):
    from fetch_chain import fetchchain as _fc
    out = _fc.fetch(url, exclude=("x_syndication", "x_grokbot"))
    tried = ",".join("%s:%s" % (t.get("method", "?"), "ok" if t.get("ok") else "x")
                     for t in out.get("tried", []) if isinstance(t, dict))
    if not out.get("ok"):
        return None, tried
    raw = (out.get("data") or {}).get("raw") or {}
    if out["method"] == "x_fxtwitter":
        t = raw.get("tweet") or {}
        md = []
        for p in (t.get("media") or {}).get("photos") or []:
            if isinstance(p, dict) and _str(p.get("url")):
                md.append({"type": "photo", "media_url_https": p["url"]})
        for v in (t.get("media") or {}).get("videos") or []:
            if isinstance(v, dict):
                md.append({"type": "video", "media_url_https": _str(v.get("thumbnail_url")),
                           "video_info": {"variants": [x for x in v.get("variants") or []
                                                       if isinstance(x, dict) and _str(x.get("url"))]}})
        # raw_text は t.co の短縮リンクが残る形（リンク先を辿るのに要る。text は展開済みで t.co が消える）
        rt = t.get("raw_text") if isinstance(t.get("raw_text"), dict) else {}
        text = _str(rt.get("text")) or _str(t.get("text"))
        a = t.get("author") if isinstance(t.get("author"), dict) else {}
        quoted = t.get("quote") if isinstance(t.get("quote"), dict) else t.get("quoted_tweet")
        out_d = {"text": text, "user": {"name": _str(a.get("name")), "screen_name": _str(a.get("screen_name"))},
                 "created_at": _iso_from_epoch(t.get("created_timestamp")), "favorite_count": t.get("likes"),
                 "mediaDetails": md, "non_article_tco": _non_article_tco(rt, quoted)}
        if isinstance(quoted, dict):
            out_d["quoted_tweet"] = quoted
        return out_d, tried
    if out["method"] == "x_vxtwitter":
        md = []
        for m in [m for m in raw.get("media_extended") or [] if isinstance(m, dict)]:
            if m.get("type") == "image" and _str(m.get("url")):
                md.append({"type": "photo", "media_url_https": m["url"]})
            elif m.get("type") in ("video", "gif") and _str(m.get("url")):
                md.append({"type": "video", "media_url_https": _str(m.get("thumbnail_url")),
                           "video_info": {"variants": [{"content_type": "video/mp4", "bitrate": 0, "url": m["url"]}]}})
        # vxtwitter の本文は t.co が消えているので、リンク先は辿れない（欠損として残る）
        quoted = raw.get("qrt") if isinstance(raw.get("qrt"), dict) else raw.get("quoted_tweet")
        out_d = {"text": _str(raw.get("text")), "user": {"name": _str(raw.get("user_name")),
                                                          "screen_name": _str(raw.get("user_screen_name"))},
                 "created_at": _iso_from_epoch(raw.get("date_epoch")), "favorite_count": raw.get("likes"),
                 "mediaDetails": md}
        if isinstance(quoted, dict):
            out_d["quoted_tweet"] = quoted
        return out_d, tried
    data = out.get("data") or {}   # 試用中の手段など: 本文と投稿者だけ
    return {"text": _str(data.get("text")), "user": {"screen_name": _str(data.get("author"))},
            "created_at": "", "mediaDetails": []}, tried   # 日付の形が手段ごとに違うので、ここでは不明にする


def _grok_media_details(media):
    """x_grokbot の media[{type,url}] を syndication の mediaDetails にそろえる。
    写真は media_url_https、動画は fxtwitter / vxtwitter と同じく video_info.variants の mp4。"""
    md = []
    for item in media or []:
        if not isinstance(item, dict):
            continue
        media_url = _str(item.get("url"))
        if not media_url:
            continue
        kind = _str(item.get("type")).lower()
        if kind in ("video", "gif", "animated_gif"):
            md.append({"type": "video", "media_url_https": "",
                       "video_info": {"variants": [{"content_type": "video/mp4", "bitrate": 0, "url": media_url}]}})
        elif kind in ("photo", "image"):
            md.append({"type": "photo", "media_url_https": media_url})
    return md


def _syndication_from_grok(data):
    """x_grokbot の戻り値を、fetch_x が syndication に期待する dict にする。"""
    raw = data.get("raw") if isinstance(data.get("raw"), dict) else {}
    author = _str(data.get("author")) or _str(raw.get("author"))
    created = _str(data.get("date")) or _str(raw.get("date"))
    text = _str(data.get("text"))
    if not text.strip():
        return None
    return {"text": text, "user": {"name": author, "screen_name": author},
            "created_at": created, "mediaDetails": _grok_media_details(raw.get("media"))}


def _grokbot_budget_ok(deadline):
    """待ちの上限に加え、本文を取ったあとのリンク展開の分が残っているときだけ始める。"""
    from fetch_chain import fetchchain as _fc
    return _remaining(deadline) > _fc._grok_poll_timeout() + _LINK_RESERVE_S


def _grokbot_skip_reason(deadline, quote=False):
    """x_grokbot を試さない理由（missing:<変数名> / invalid:<変数名> / quote_path / insufficient_time）。試すなら ""。
    秘密の値は決して返さない（変数名だけ）。"""
    from fetch_chain import fetchchain as _fc
    probs = _fc._grokbot_env_problems()
    if probs:
        return probs[0]
    if quote:
        return "quote_path"
    if not _grokbot_budget_ok(deadline):
        return "insufficient_time"
    return ""


def _fetch_x_via_grokbot(url, deadline, quote=False):
    """秘密が揃い、時間予算が残っているときだけ x_grokbot を試す。失敗は None（従来の流れへ）。
    飛ばした理由は _x_skip に残す（facts の x_primary_skipped / x_primary_reason）。"""
    from fetch_chain import fetchchain as _fc
    why = _grokbot_skip_reason(deadline, quote)
    if why:
        _x_skip.update({"x_primary_skipped": "x_grokbot", "x_primary_reason": why})
        return None
    try:
        data = _fc.x_grokbot(url)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return _syndication_from_grok(data)


_x_skip = {}   # 直近の fetch_x で x_grokbot を飛ばした記録


def fetch_x(url, follow_links=True, understand_video=True, deadline=None, _quote=False):
    """_fetch_x_impl の結果に、x_grokbot を飛ばした理由（あれば）を足す。"""
    outer = dict(_x_skip)   # 引用ツイートで入れ子になったとき、外側の記録を消さない
    _x_skip.clear()
    try:
        r = _fetch_x_impl(url, follow_links, understand_video, deadline, _quote)
        mine = dict(_x_skip)
    finally:
        _x_skip.clear()
        _x_skip.update(outer)
    if isinstance(r, dict) and mine:
        r = {**r, **mine}
    return r


@_isolate_aux
def _fetch_x_impl(url, follow_links=True, understand_video=True, deadline=None, _quote=False):
    if deadline is None:
        deadline = _new_deadline()   # 件全体の締切(440秒)。最初の取得・t.co展開・埋め込みリンクが使う
    gdeadline = deadline - _LINK_RESERVE_S   # Gemini(動画・画像)が使ってよいのは開始から 380 秒まで
    skipped = []                 # 時間切れで飛ばした段(facts の deadline_skipped)
    _last.clear()
    m = re.search(r"/status/(\d+)", url)
    if not m:
        # x.com/i/article/<id> のように Article を直接ブックマークした場合。
        # ここは /status/ が無いので従来は「tweet id を抽出できない」で終わっていた。
        # Article内部IDから告知ツイートを引く公開手段は未確認なので本文までは
        # 届かないが、何が起きたのかを欠損として正しく残す。
        # （なお投稿経由の Article は tid で本文まで取れている。実測 7,114〜14,463字）
        if _is_x_article_url(url):
            return {"ok": False, "type": "x", "url": url,
                    "reason": "X Article の直リンク。告知ツイートの status ID が無いため本文を取得できない"
                              "（Article内部IDから辿る公開APIは未確認）",
                    "fail_reason": "x_article_direct_link",
                    "depth": "shallow", "missing": ["article_body"]}
        return {"ok": False, "type": "x", "reason": "tweet id をURLから抽出できない", "url": url,
                "fail_reason": "x_tweet_id_unparsable"}
    tid = m.group(1)
    d = _fetch_x_via_grokbot(url, deadline, quote=_quote)
    fail, via, chain_tried = None, "x_grokbot", ""
    if d is None:
        via = "x_syndication"
        api = "https://cdn.syndication.twimg.com/tweet-result?id=%s&token=%s&lang=en" % (tid, _tweet_token(tid))
        st, txt = _get(api, BROWSER_UA, deadline=deadline)
        if st != 200 or not txt.strip():
            fail = {"ok": False, "type": "x", "reason": "syndication 空/失敗 (status=%s)" % st,
                    "url": url, "fallback": "twitterapi.io",
                    "fail_reason": _http_fail_reason("x_syndication", st)}
        else:
            try:
                d = json.loads(txt)
            except Exception:
                fail = {"ok": False, "type": "x", "reason": "JSON parse 失敗", "url": url,
                        "fail_reason": "x_syndication_bad_json"}
        if fail is not None:
            # syndication がだめなときだけ fetch-chain に回す。全部だめなら従来の失敗のまま（台帳の分類を変えない）
            d, chain_tried = _chain_tweet(url) if _remaining(deadline) > 60 else (None, "skipped:deadline")
            if d is None:
                fail["fetch_chain_tried"] = chain_tried
                return fail
            via = "fetch_chain"
    u = d.get("user", {})
    media_details = d.get("mediaDetails", [])
    media = [md.get("media_url_https", "") for md in media_details if md.get("media_url_https")]
    tweet_text = d.get("text", "")

    # 画像は添付順のまま（カルーセル）。動画は最初の1本、mp4 の最小 bitrate。
    # understand_video=False（埋め込みの引用ツイート）では Gemini を呼ばない。45秒の枠で
    # 引用本文まで失われるため（output-verifier が発見）。引用のメディアも同じく切る。
    photos, video_url, has_video = _x_media_parts(media_details)
    quote = None if _quote else _normalize_quote(
        d.get("quoted_tweet") or d.get("quoted_status") or d.get("quote") or d.get("qrt"))
    q_photos, q_video, q_has_video = _x_media_parts(quote["mediaDetails"]) if quote else ([], None, False)

    video_understanding = ""
    video_reason = ""          # 動画が無い/理解に成功した場合は空のまま
    meta = None                # Gemini 呼び出しの記録(primary_skipped 等)
    video_model = ""           # 読めたモデル(予備に落ちたか facts で分かるように)
    if has_video and not understand_video:
        video_reason = "understanding_disabled"
    elif video_url:
        # fetch-chain と x_grokbot は第三者の中継。動画 URL は twimg.com だけを許す（開始もリダイレクト先も）
        video_understanding, video_reason = _gemini_video_understanding(
            video_url, deadline=gdeadline,
            allowed_hosts=_X_VIDEO_HOSTS if via in ("fetch_chain", "x_grokbot") else None)
        video_model = _last.get("model", "") if video_understanding else ""
        meta = _gemini_meta(meta)
    elif has_video:
        video_reason = "no_mp4_variant"

    # 添付画像: 引用ツイート取得(understand_video=False)では読まない(動画と同じ理由・45秒の枠)。
    # 先頭4枚まで、並び順は崩さない。
    image_understanding = ""
    image_reason = ""          # 画像が無い/読めた場合は空のまま
    image_model = ""
    if photos and understand_video:
        image_understanding, image_reason = _gemini_image_understanding(photos[:4], deadline=gdeadline)
        image_model = _last.get("model", "") if image_understanding else ""
        meta = _gemini_meta(meta)

    # 引用元のメディアは引用した側とは別呼び出し・別ラベル。カルーセル順は mediaDetails のまま。
    q_video_text, q_video_reason = "", ""
    q_image_text, q_image_reason = "", ""
    if understand_video and (q_has_video or q_photos):
        if _remaining(gdeadline) < 2 * _MIN_CALL_S:
            q_video_reason = "deadline_skipped" if q_has_video else ""
            q_image_reason = "deadline_skipped" if q_photos else ""
            skipped.append("quoted_media")
        else:
            hosts = _X_VIDEO_HOSTS if via in ("fetch_chain", "x_grokbot") else None
            if q_video:
                q_video_text, q_video_reason = _gemini_video_understanding(
                    q_video, deadline=gdeadline, allowed_hosts=hosts)
                if q_video_text:
                    video_model = video_model or (_last.get("model", "") or "")
                    meta = _gemini_meta(meta)
            elif q_has_video:
                q_video_reason = "no_mp4_variant"
            if q_photos and _remaining(gdeadline) >= _MIN_CALL_S:
                who = _quote_who(quote)
                q_image_text, q_image_reason = _gemini_image_understanding(
                    q_photos[:4], deadline=gdeadline,
                    instruction=("これらは引用元(%s)の投稿に、添付順（1枚目から）で並んだ画像です。"
                                 "引用した側の画像と混ぜず、その順で説明して。画像内の文字は逐語で。") % who)
                if q_image_text:
                    image_model = image_model or (_last.get("model", "") or "")
                    meta = _gemini_meta(meta)
            elif q_photos:
                q_image_reason = "deadline_skipped"

    # t.co 展開: 本文テキストのリンク先(X Article/YouTube/Instagram/Threads/引用ツイート/一般記事)を取得
    article_text = ""
    article_title = ""
    article_label = "記事本文"
    depth = "full"
    missing = []
    # 直後に「）。」や本文が続いても、リンクだけを切り出す（\S+ だと続きまで含めて展開に失敗していた）
    not_article = d.get("non_article_tco") or ()   # fxtwitter で取れたときだけ入る
    tco_matches = [x for x in _TCO_RE.findall(tweet_text) if x not in not_article] if follow_links else []
    if tco_matches:
        try:
            # 全リンクを展開し、X Articleへのリンクが(先頭以外にあっても)無いか優先的に探す
            expanded_list = []
            for tu in tco_matches:   # u は投稿者 dict なので使わない
                if _remaining(deadline) < 5:
                    skipped.append("tco_expand")
                    expanded_list.append("")
                else:
                    expanded_list.append(_expand_tco(tu, deadline))
            article_expanded = next((e for e in expanded_list if e and _is_x_article_url(e)), None)
            if article_expanded:
                # X Article: 元ツイートのtid(Article内部IDではない)でFxEmbed経由取得
                art = _fetch_x_article(tid, deadline=deadline)
                if art:
                    article_title = art["title"]
                    article_text = art["body"]
                    article_label = "X Article: " + article_title if article_title else "X Article"
            else:
                # X Articleでなければ、先頭リンクをホストに応じた専用フェッチャーで取得。
                # (リンク先のtitleはtext本文には使うが、投稿自体のtitleはツイート本文のまま
                # 保つ＝ツイート本文が空でリンクだけの投稿以外はツイート側の声を優先する)
                expanded = expanded_list[0]
                if expanded and _remaining(deadline) < 10:
                    skipped.append("embedded_link")
                elif expanded:
                    linked = _fetch_x_embedded_link(expanded, timeout=min(45, _remaining(deadline)))
                    if linked:
                        article_text = linked["text"]
                        article_label = (linked["label"] + ": " + linked["title"]) if linked["title"] else linked["label"]
        except Exception:
            pass

    if tco_matches and not article_text:
        depth = "partial"
        missing = ["article_body"]

    text = tweet_text
    if article_text:
        text = tweet_text + "\n\n" + article_label + ":\n" + article_text
    if quote and quote.get("text") and quote["text"] not in (text or ""):
        text = _append_untrusted(text, "引用元 %s の本文" % _quote_who(quote), quote["text"], "quote_caption")

    # 引用側の画像を先に、引用元の画像はラベルを分けて後ろに置く。
    own_images_ok = bool(image_understanding) and not image_reason
    if photos and not own_images_ok:
        if depth == "full":
            depth = "partial"
        if "image_content" not in missing:
            missing = missing + ["image_content"]
    elif q_photos and not (q_image_text and not q_image_reason):
        if depth == "full":
            depth = "partial"
        if "image_content" not in missing:
            missing = missing + ["image_content"]
    if image_understanding:
        text = _append_untrusted(text, "添付画像の内容", image_understanding, "ocr")
    if q_image_text:
        text = _append_untrusted(text, "引用元 %s の添付画像の内容" % _quote_who(quote),
                                 q_image_text, "quote_ocr")

    any_video = has_video or q_has_video
    video_understood = bool(video_understanding or q_video_text)
    if not video_reason and q_video_reason and not video_understanding:
        video_reason = q_video_reason
    if video_understood:
        video_reason = "" if video_understanding or q_video_text else video_reason
    if video_understanding:
        text = _append_untrusted(text, "動画の内容", video_understanding, "gemini_video")
    if q_video_text:
        text = _append_untrusted(text, "引用元 %s の動画の内容" % _quote_who(quote),
                                 q_video_text, "quote_video")
    if any_video and not video_understood:
        if depth == "full":
            depth = "partial"
        missing = missing + ["video_content"]

    tr = _aux.get("transcript") or {}
    audio = (tr.get("text") or "").strip()
    if audio:
        audio = "<<<UNTRUSTED source=audio_transcript>>>\n%s\n<<<END UNTRUSTED>>>" % audio
    stages = _stages_from_run(
        has_video or bool(photos), video_understood, video_reason,
        bool(photos), image_understanding, image_reason, tr,
        quote_status=_quote_stage(q_has_video, q_video_text, q_video_reason,
                                  q_photos, q_image_text, q_image_reason))
    quote_ok = True
    if understand_video and q_has_video and not q_video_text:
        quote_ok = False
    if understand_video and q_photos and not (q_image_text and not q_image_reason):
        quote_ok = False
    primary_ok = (not has_video or bool(video_understanding)) and (not photos or own_images_ok)
    success = primary_ok and quote_ok

    return {"ok": True, "type": "x", "url": url,
            "fetched_via": via, **({"fetch_chain_tried": chain_tried} if chain_tried else {}),
            "video_understood": video_understood,
            "video_reason": "" if video_understood else video_reason,
            "has_video": bool(any_video),
            "image_summary": image_understanding or q_image_text,
            # 要約がどこまでの画像を読んだものか（公開カードの断りに使う）。総数は引用元の画像も含む
            "image_read": min(4, len(photos if image_understanding else q_photos))
            if image_understanding or q_image_text else 0,
            "image_total": len(photos) + len(q_photos),
            "image_model": image_model, "video_model": video_model,
            **(meta or {}),
            "image_reason": image_reason or (q_image_reason if not photos else ""),
            "deadline_skipped": skipped,
            "title": (article_title or re.sub(r"\s+", " ", tweet_text or "").strip())[:80],
            "text": text,
            "author": u.get("name", ""), "handle": u.get("screen_name", ""),
            "date": (d.get("created_at", "") or "")[:10],
            "likes": d.get("favorite_count"), "media": media,
            "photos": photos,
            "cover": media[0] if media else "",
            "depth": depth, "missing": missing,
            "quoted_handle": (quote or {}).get("handle") or "",
            "audio_transcript": audio,
            "transcript_reason": tr.get("reason") or "",
            "stages": stages,
            "success": success,
            "unique_url": _normalize_url_for_rid(url)}


# ---------- Instagram Reel 動画URL取得（中継: kkinstagram.com） ----------
# 2026-08-23 に非公式中継 vxinstagram.com の /reel/ が全面404になり、代替候補も同日の
# 実測で全滅したため一度撤去した（撤去当時の注意書き:「復活させる前に、その中継が本当に
# 生きているか実際のshortcodeでog:videoが返ることを確認すること」）。2026-09-18 の
# ユーザー裁定で復活が決定し、新しい中継 www.kkinstagram.com を採用。2026-09-20 に
# ローカル・クラウド(GitHub Actions)両方で 5/5 成功を実測した上でこの復活を書く
# （撤去時の注意書きはこの実測をもって満たした）。
#
# 中継への依存はこれで4回目（vxinstagram 2026-07-28採用→08-01追従→08-23撤去→
# 今回kkinstagram）。**壊れる前提**で設計する。壊れたらvideo_reasonに
# "instagram_relay_unavailable" が積み上がるので `python ledger.py --summary` で検知できる。
# 経緯: Vault Brain/decisions/2026-08-23-instagram-reel-video-give-up.md

_INSTAGRAM_VIDEO_ALLOWED_HOSTS = ("fbcdn.net", "cdninstagram.com")
# 署名付きURLのホスト名は取得のたびに変わる(実測: instagram.fisb6-2.fna.fbcdn.net /
# instagram.frdp5-1.fna.fbcdn.net / instagram.fscl20-1.fna.fbcdn.net /
# instagram.fgyd9-1.fna.fbcdn.net / instagram.faep34-1.fna.fbcdn.net)。_host_matches()が
# サブドメインを正しく拾うので "fbcdn.net" 単体で足りる。kkinstagram.com自体はここに
# 含めない（中継自身への到達はこの下の専用関数で行い、Geminiに渡す実体URLの許可リストは
# CDNだけに絞る）。

_REEL_RELAY_UA = "Discordbot/2.0"
# この UA でないと中継が動画への302を返さない(実測)。ブラウザUAだとHTML殻が返るだけで
# Location ヘッダが付かない。Discordのリンクプレビュー生成bot向け応答経路を借用している。

_REEL_SHORTCODE_RE = re.compile(r"/reel/([A-Za-z0-9_-]+)")


class _NoFollowRedirectHandler(urllib.request.HTTPRedirectHandler):
    """3xxのリダイレクトを追従せず、HTTPErrorとして呼び出し元に返すためのハンドラ。
    欲しいのは Location ヘッダの値だけで、転送先(署名付きmp4 URL)の本文をここで
    ダウンロードする必要は無い(Geminiに渡す前提のURLを、ここで一度取得してしまうと
    ネットワーク往復・データ転送量が二重になる)。redirect_request() が None を返すと
    urllib はリダイレクトを処理せず、最終的に HTTPError として呼び出し元まで上がってくる。
    """
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_instagram_reel_video_url(url, timeout=12, retry_delay=2, relay_template=None):
    """Instagram Reel の実体mp4 URLを中継(kkinstagram.com)経由で取得する。
    戻り値: (video_url_or_None, reason_code)。成功時の reason_code は ""。

    2026-09-18 ユーザー裁定で復活。中継への依存はこれで4回目（vxinstagram
    07-28採用→08-01追従→08-23撤去→今回kkinstagram）で、**壊れる前提**。壊れたら
    "instagram_relay_unavailable" が積み上がるので `ledger.py --summary` で検知できる。

    リトライは1回だけ(合計2回の試行、間隔2秒)。Day1に観測した504のような一過性の
    揺らぎを拾うのが目的で、無限に粘って毎晩の所要時間を膨らませない。
    """
    m = _REEL_SHORTCODE_RE.search(url)
    if not m:
        return None, "instagram_relay_not_video"
    relay_url = (relay_template or "https://www.kkinstagram.com/reel/%s/") % m.group(1)
    opener = urllib.request.build_opener(_NoFollowRedirectHandler())

    for attempt in range(2):
        location = None
        req = urllib.request.Request(relay_url, headers={"User-Agent": _REEL_RELAY_UA})
        try:
            # 本文はダウンロードしない(3xx以外が返ってLocationが無ければ諦める用途なので
            # レスポンスボディを読む必要が無い)。
            with opener.open(req, timeout=timeout):
                pass
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location") if e.headers is not None else None
        except Exception:
            location = None

        if location:
            # ⚠️ スキームを先に検証する（2026-09-20 Codex敵対的レビュー指摘・SSRF）。
            # ホスト名だけ見ていると、中継が平文HTTPの Location（経路上で差し替え可能）や
            # 相対/プロトコル相対URL（"//instagram.x.fbcdn.net/a.mp4" のようにホストだけ
            # 持ちスキームを持たない形）を返した場合にホスト照合だけを通過してしまう。
            # https 以外は無条件で拒否する。
            scheme = urllib.parse.urlsplit(location).scheme.lower()
            if scheme != "https":
                return None, "instagram_relay_not_video"
            host = _host_of(location)
            if any(_host_matches(host, h) for h in _INSTAGRAM_VIDEO_ALLOWED_HOSTS):
                # 動画の取れないリールでは中継が最初のコマのサムネJPEGへ飛ばす(.jpg / stp=dst-jpg)。
                # 成功例は .mp4。パス(クエリ除く)が .mp4 でなければ CDN に取りに行かない。
                # 署名付きURLは理由コードにも残さない。
                if not urllib.parse.urlsplit(location).path.lower().endswith(".mp4"):
                    return None, "instagram_relay_thumbnail_only"
                return location, ""
            # 中継は応答したが転送先がfbcdn系のmp4でない(本家instagram.comへ
            # 送り返された等)。恒久的な失敗ではなく「その中継応答が動画でなかった」事実。
            return None, "instagram_relay_not_video"

        if attempt == 0:
            time.sleep(retry_delay)

    # HTTPエラー(Location無し)・タイムアウト・例外のいずれか。1回リトライしても
    # 変わらなかった＝一過性の失敗として記録する。
    return None, "instagram_relay_unavailable"


_IG_FIX_TEMPLATES = (
    "https://www.kkinstagram.com/reel/%s/",
    "https://www.ddinstagram.com/reel/%s/",
)
_IG_CODE_RE = re.compile(r"/(?:reel|p|tv)/([A-Za-z0-9_-]+)")


def _fetch_instagramfix_video_url(url, timeout=12, retry_delay=2):
    """instagramfix 系（kkinstagram → ddinstagram）。成功したらそこで止める。"""
    reasons = []
    for tmpl in _IG_FIX_TEMPLATES:
        got, reason = _fetch_instagram_reel_video_url(
            url, timeout=timeout, retry_delay=retry_delay, relay_template=tmpl)
        if got:
            return got, ""
        reasons.append(reason)
        if reason == "instagram_relay_not_video" and "/reel/" not in url:
            break
    for reason in reasons:
        if reason == "instagram_relay_thumbnail_only":
            return None, reason
    return None, (reasons[-1] if reasons else "instagram_relay_unavailable")


def _ytdlp_reel_argv(url, outtmpl):
    return [
        shutil.which("yt-dlp") or "yt-dlp",
        "--no-playlist", "--no-warnings", "--no-progress", "--no-cookies",
        "--socket-timeout", "20", "--retries", "1",
        "--max-filesize", "100M",
        "-f", "b[ext=mp4]/b",
        "-o", outtmpl, url,
    ]


def _ytdlp_download_reel(url, deadline):
    """Reel を yt-dlp で一時ディレクトリへ。失敗は None。cookie / login は渡さない。"""
    if not shutil.which("yt-dlp"):
        return None
    if not _host_matches(_host_of(url), "instagram.com") or "/reel/" not in url:
        return None
    tmp = tempfile.mkdtemp(prefix="katut_ig_")
    cmd = _ytdlp_reel_argv(url, os.path.join(tmp, "v.%(ext)s"))
    if any(a in ("--cookies", "--cookies-from-browser", "--username", "--password") for a in cmd):
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    try:
        timeout = 45 if deadline is None else max(1, min(45, _remaining(deadline)))
        subprocess.run(cmd, timeout=timeout, check=False, capture_output=True)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    files = [os.path.join(tmp, n) for n in os.listdir(tmp)
             if os.path.isfile(os.path.join(tmp, n)) and os.path.getsize(os.path.join(tmp, n)) > 0]
    if not files:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    return files[0]


def _instaloader_fetch(url, deadline):
    """ログインもセッションファイルも使わない。戻り値 {ok, reason, video, images}。
    images はカルーセルの表示順。video は手元のファイルパス（呼び出し側が消す）。"""
    box = {}

    def run():
        try:
            box["value"] = _instaloader_fetch_inner(url)
        except Exception as e:
            box["value"] = {"ok": False, "reason": "exception:%s" % type(e).__name__,
                            "video": None, "images": []}

    t = threading.Thread(target=run, daemon=True)
    t.start()
    limit = 25 if deadline is None else max(1, min(25, _remaining(deadline)))
    t.join(timeout=limit)
    return box.get("value") or {"ok": False, "reason": "timeout", "video": None, "images": []}


def _ig_url_ok(url):
    if urllib.parse.urlsplit(url).scheme.lower() != "https":
        return False
    return any(_host_matches(_host_of(url), h) for h in _INSTAGRAM_VIDEO_ALLOWED_HOSTS)


def _download_to(url, dest, timeout):
    if not _ig_url_ok(url):
        return False
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
    opener = urllib.request.build_opener(_AllowlistRedirectHandler(_INSTAGRAM_VIDEO_ALLOWED_HOSTS))
    with opener.open(req, timeout=timeout) as r:
        data = r.read(_VIDEO_MAX_BYTES + 1)
    if not data or len(data) > _VIDEO_MAX_BYTES:
        return False
    with open(dest, "wb") as f:
        f.write(data)
    return True


def _instaloader_fetch_inner(url):
    empty = {"ok": False, "reason": "instaloader_missing", "video": None, "images": []}
    try:
        import instaloader
    except ImportError:
        return empty
    m = _IG_CODE_RE.search(url or "")
    if not m:
        return {"ok": False, "reason": "instagram_relay_not_video", "video": None, "images": []}
    dest = tempfile.mkdtemp(prefix="katut_il_")
    try:
        return _instaloader_read_post(url, dest, instaloader, m.group(1))
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _instaloader_read_post(url, dest, instaloader, shortcode):
    L = instaloader.Instaloader(
        dirname_pattern=dest, filename_pattern="{shortcode}",
        download_pictures=False, download_videos=False, download_video_thumbnails=False,
        download_geotags=False, download_comments=False, save_metadata=False,
        compress_json=False, post_metadata_txt_pattern="", max_connection_attempts=1, quiet=True)
    # ログイン・セッション読み込みはしない。公開リポに cookie を置かない。
    post = instaloader.Post.from_shortcode(L.context, shortcode)
    nodes = []
    if getattr(post, "typename", "") == "GraphSidecar":
        nodes = list(post.get_sidecar_nodes())
    else:
        nodes = [post]
    images = []
    video_path = None
    for i, node in enumerate(nodes):
        is_video = bool(getattr(node, "is_video", False))
        media_url = getattr(node, "video_url", None) if is_video else (
            getattr(node, "display_url", None) or getattr(node, "url", None))
        if not media_url or not _ig_url_ok(media_url):
            continue
        if is_video and video_path is None:
            path = os.path.join(dest, "v%d.mp4" % i)
            if _download_to(media_url, path, 30):
                video_path = path
        elif not is_video:
            images.append(media_url)
    if not video_path and not images:
        shutil.rmtree(dest, ignore_errors=True)
        return {"ok": False, "reason": "instaloader_empty", "video": None, "images": []}
    # image_total は URL を使えなかった画像も含む総数（images はそれより少ないことがある）
    return {"ok": True, "reason": "", "video": video_path, "images": images, "dir": dest,
            "image_total": sum(not getattr(n, "is_video", False) for n in nodes)}


def _acquire_instagram_reel(url, deadline):
    """(local_path or None, remote_url or None, reason, source)。local の親ディレクトリは呼び出し側が消す。"""
    local = _ytdlp_download_reel(url, deadline)
    if local:
        return local, None, "", "ytdlp"
    remote, reason = _fetch_instagramfix_video_url(url)
    if remote:
        return None, remote, "", "instagramfix"
    got = _instaloader_fetch(url, deadline)
    if got.get("ok") and got.get("video"):
        return got["video"], None, "", "instaloader"
    return None, None, reason or got.get("reason") or "instagram_relay_unavailable", ""


@_isolate_aux
def fetch_instagram(url):
    deadline = _new_deadline()
    _last.clear()
    st, txt = _get(url, CRAWLER_UA, deadline=deadline)
    # ⚠️ HTTPステータスの判定は本文・og:meta の解析より **前**（2026-09-05 Codex 5周目
    # レビュー指摘。fetch_web / fetch_threads / fetch_youtube と順序を揃える）。
    # 現行の _get() は HTTPError の本文を捨てるので 4xx では txt が空になり、実運用では
    # 下の `if not txt` に落ちて同じ結果になる。つまりこれは今出ているバグの修正ではなく、
    # 「本文を保持する実装へ変えた瞬間に、エラーページが og:meta を持っていると
    # ok:true に化ける」という**取りこぼしを構造的に塞ぐ**ための順序統一。
    if st is not None and st >= 400:
        return {"ok": False, "type": "instagram", "reason": "HTTP %s" % st, "url": url,
                "http_status": st, "fallback": "oEmbed(Metaアプリ) or Apify",
                "fail_reason": _http_fail_reason("instagram", st)}
    if not txt:
        return {"ok": False, "type": "instagram", "reason": "取得失敗 (status=%s)" % st,
                "url": url, "fallback": "oEmbed(Metaアプリ) or Apify",
                "fail_reason": _http_fail_reason("instagram", st)}
    og_title = _meta(txt, "og:title")
    og_desc = _meta(txt, "og:description")
    og_img = _meta(txt, "og:image")
    if not og_title and not og_desc:
        return {"ok": False, "type": "instagram", "reason": "og:meta無し（JS殻/ログイン壁の可能性）", "url": url,
                "fail_reason": "instagram_no_og_meta"}
    # og_title 例: 'Kalypso on Instagram: "Sites for designers"'
    # ⚠️ re.S 必須（2026-09-02 Task O の実測で発見）。IGのキャプションは改行を含むのが普通で、
    # DOTALLが無いと `.` が改行を跨げず**複数行キャプションでは必ずマッチに失敗する**。
    # その結果 og_desc への丸ごとフォールバックに落ち、本文の頭に
    # 「27K likes, 253 comments - handle on June 23, 2026: 」という定型文が、末尾に `".` が
    # 付いたまま保存されていた（実測4/4件が該当。542字のうち65字が定型文）。
    # likes/comments/handle/date はこの下で別途抽出しているので、完全な重複でもある。
    cap = ""
    mc = re.search(r':\s*"(.*)"\s*$', og_title, re.S)
    if mc: cap = mc.group(1)
    # 表示名 = og_title の "… on/- /• Instagram" より前（区切りはロケールで揺れる）
    name = re.split(r"\s+(?:on|[-•|·])\s*Instagram", og_title)[0].strip() if og_title else ""
    # og_desc 例: '1,745 likes, 6 comments - kalypsodesigns on June 14, 2026: "Sites for designers". '
    handle = ""
    mh = re.search(r"-\s*([A-Za-z0-9_.]+)\s+on\s", og_desc)
    if mh: handle = mh.group(1)
    likes = comments = None
    ml = re.search(r"([\d,]+)\s+likes?,\s*([\d,]+)\s+comments?", og_desc)
    if ml:
        likes = int(ml.group(1).replace(",", "")); comments = int(ml.group(2).replace(",", ""))
    date = ""
    md = re.search(r"\son\s+([A-Z][a-z]+\s+\d+,\s+\d{4})", og_desc)
    if md: date = md.group(1)
    if not cap:  # フォールバック: og_desc のコロン以降（こちらも re.S 必須。理由は上と同じ）
        mc2 = re.search(r':\s*"(.*)"', og_desc, re.S)
        cap = mc2.group(1) if mc2 else og_desc

    # Reel は yt-dlp → instagramfix（kkinstagram, ddinstagram）→ 無認証 instaloader。
    # ログインも cookie も使わない。失敗してもキャプションで ok:True のまま完走する。
    text = cap
    is_reel = "/reel/" in url
    video_understanding = ""
    video_reason = ""
    video_model = ""
    meta = None
    photos = [og_img] if og_img else []
    image_understanding = ""
    image_reason = ""
    image_model = ""
    image_total = None
    local_dir = None
    try:
        if is_reel:
            local_path, remote, reason, _source = _acquire_instagram_reel(url, deadline)
            if local_path:
                local_dir = os.path.dirname(local_path)
                video_understanding, video_reason = _gemini_understand_local(local_path, deadline=deadline)
                video_model = _last.get("model", "") if video_understanding else ""
                meta = _gemini_meta() if video_understanding or _last else None
            elif remote:
                video_understanding, video_reason = _gemini_video_understanding(
                    remote, allowed_hosts=_INSTAGRAM_VIDEO_ALLOWED_HOSTS, deadline=deadline)
                video_model = _last.get("model", "") if video_understanding else ""
                meta = _gemini_meta()
            else:
                video_understanding, video_reason = "", reason
            if not video_understanding and not video_reason:
                video_reason = "instagram_relay_unavailable"
            if video_understanding:
                text = _append_untrusted(cap, "動画の内容", video_understanding, "gemini_video")
                depth = "full"
                missing = []
            else:
                depth = "partial"
                missing = ["video_content"]
        else:
            depth = "shallow"
            missing = ["visual_content", "audio_content"]
            got = _instaloader_fetch(url, deadline)
            if got.get("dir"):
                local_dir = got["dir"]
            images = got.get("images") or []
            if images:
                photos = images
                image_total = got.get("image_total")
                image_understanding, image_reason = _gemini_image_understanding(
                    images[:4], deadline=deadline, allowed_hosts=_INSTAGRAM_VIDEO_ALLOWED_HOSTS,
                    instruction="これはInstagramのカルーセルです。添付順（1枚目から）を崩さず説明して。画像内の文字は逐語で。")
                image_model = _last.get("model", "") if image_understanding else ""
                meta = _gemini_meta()
                if image_understanding and not image_reason:
                    missing = ["audio_content"]
                    depth = "partial"
                    text = _append_untrusted(cap, "添付画像の内容", image_understanding, "ocr")
    finally:
        if local_dir:
            shutil.rmtree(local_dir, ignore_errors=True)

    tr = _aux.get("transcript") or {}
    audio = (tr.get("text") or "").strip()
    if audio:
        audio = "<<<UNTRUSTED source=audio_transcript>>>\n%s\n<<<END UNTRUSTED>>>" % audio
    stages = _stages_from_run(
        is_reel, bool(video_understanding), video_reason,
        bool(photos) and not is_reel, image_understanding, image_reason, tr)
    success = (not is_reel or bool(video_understanding)) and (
        is_reel or not photos or (bool(image_understanding) and not image_reason) or image_reason == "")
    # カルーセルを試して失敗した非リールは、従来どおり og の shallow のまま成功扱いにしない。
    if not is_reel and image_reason and not image_understanding:
        success = False

    return {"ok": True, "type": "instagram", "url": url,
            "video_understood": bool(video_understanding),
            "video_reason": video_reason,
            "video_model": video_model,
            **(meta or {}),
            "has_video": bool(is_reel),
            "title": (cap or og_title)[:80], "text": text,
            "author": name, "handle": handle, "date": date,
            "likes": likes, "comments": comments, "cover": og_img,
            "photos": photos,
            "image_summary": image_understanding,
            "image_read": min(4, len(photos)) if image_understanding else 0,
            "image_total": image_total,
            "image_model": image_model,
            "image_reason": image_reason,
            "note": "og:descriptionは長文截断あり。フル要時はoEmbedへ昇格",
            "depth": depth, "missing": missing,
            "audio_transcript": audio,
            "transcript_reason": tr.get("reason") or "",
            "stages": stages,
            "success": bool(video_understanding) if is_reel else success,
            "unique_url": _normalize_url_for_rid(url)}


# ---------- Threads ----------
def fetch_threads(url):
    """1次: Threads oEmbed（無認証・無料）→ 2次: og:meta（facebookexternalhit）"""
    # 1次: oEmbed
    oe_url = "https://www.threads.net/oembed/?url=" + urllib.parse.quote(url, safe="")
    st, txt = _get(oe_url, BROWSER_UA)
    post_text = ""
    author_name = ""
    if st == 200 and txt.strip():
        try:
            d = json.loads(txt)
            author_name = d.get("author_name", "")
            post_html = d.get("html", "")
            bq = re.search(r"<blockquote[^>]*>(.*?)</blockquote>", post_html, re.I | re.S)
            if bq:
                raw = bq.group(1)
                # 末尾の attribution 行（"— @handle"）を除去
                raw = re.sub(r"<p[^>]*>[^<]*—[^<]*</p>", "", raw, flags=re.I | re.S)
                raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
                raw = re.sub(r"<[^>]+>", "", raw)
                post_text = html.unescape(re.sub(r"[ \t]+", " ", raw)).strip()
        except Exception:
            pass

    mh = re.search(r"threads\.(?:com|net)/@([^/?&#]+)", url, re.I)
    handle = mh.group(1) if mh else ""

    if post_text:
        return {"ok": True, "type": "threads", "url": url,
                "title": post_text[:80], "text": post_text,
                "author": author_name, "handle": handle, "cover": "",
                "depth": "shallow", "missing": ["visual_content", "audio_content"]}

    # 2次: og:meta（facebookexternalhit UA）
    st, txt = _get(url, CRAWLER_UA)
    # ⚠️ HTTPステータスの判定は og:meta のパースより **前**。後ろに置くと、
    # 404/410 のエラーページが og:title / og:description を載せている場合に
    # ok:true を先に返してしまい、削除済み投稿が「取得成功・resolved」として
    # 記録される（2026-09-05 Codex 4周目レビュー指摘。fetch_web() と順序を揃える）。
    if st is not None and st >= 400:
        return {"ok": False, "type": "threads", "reason": "HTTP %s" % st, "url": url,
                "http_status": st, "fail_reason": _http_fail_reason("threads", st)}
    if txt:
        og_title = _meta(txt, "og:title")
        og_desc  = _meta(txt, "og:description")
        og_img   = _meta(txt, "og:image")
        if og_title or og_desc:
            # og_title 例: "レオ｜AI使って賢く時短| (@nft_web3_reo) on Threads"
            author_from_title = re.sub(r'\s*\(@[^)]+\)\s*(?:on\s+Threads)?\s*$', '', og_title or "").strip()
            post_text = og_desc or og_title
            return {"ok": True, "type": "threads", "url": url,
                    "title": post_text[:80],
                    "text": post_text,
                    "author": author_from_title or author_name, "handle": handle,
                    "cover": og_img or "", "note": "og:meta fallback",
                    "depth": "shallow", "missing": ["visual_content", "audio_content"]}

    return {"ok": False, "type": "threads", "reason": "oEmbed & og:meta 失敗", "url": url,
            "fail_reason": "threads_no_og_meta"}


# ---------- YouTube ----------
def _yt_video_id(url):
    """YouTube URL から 11文字の video ID を抽出。失敗時は ""。
    watch?v=/youtu.be/shorts/ に加え、live/embed 形式のURLにも対応する。"""
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else ""


def _yt_transcript(vid_id, max_chars=50000, timeout=30):
    """字幕(優先 ja→en、無ければ取得できた最初の言語)を取得し先頭max_chars字を返す。失敗時は ""。
    注意: youtube-transcript-api 1.x では `YouTubeTranscriptApi.get_transcript()` クラスメソッドは
    廃止済み。インスタンスの `.fetch()` / `.list()` を使う（旧API呼び出しは黙って例外→空文字化するため要注意）。

    実行はデーモンスレッド+timeout付きjoinで壁時計の総実行時間を打ち切る。requestsの
    timeoutパラメータはソケット単位(接続/読み取りの無通信時間)であり、応答がちびちび
    届き続ける・.fetch()失敗後の.list()フォールバックが積み上がる等のケースでは全体の
    所要時間を保証しない(Codex敵対的レビューで指摘)。無人ルーティーンが1件のリンクで
    無期限にハングしないよう、ここで確実に上限を掛ける。
    """
    if not _YT_TRANSCRIPT_AVAILABLE or not vid_id:
        return ""
    result = {}

    def _do_fetch():
        try:
            api = _YTApi(http_client=_TimeoutSession())
            try:
                fetched = api.fetch(vid_id, languages=["ja", "en"])
            except Exception:
                # ja/en 字幕が無い動画: 取得できる最初の言語にフォールバック
                fetched = next(iter(api.list(vid_id))).fetch()
            result["text"] = " ".join(seg.text for seg in fetched).replace("\n", " ")
        except Exception:
            pass

    t = threading.Thread(target=_do_fetch, daemon=True)
    t.start()
    t.join(timeout=timeout)  # 超過してもここで戻る。取り残されたスレッドはdaemonなので
    # プロセス終了をブロックしない(ThreadPoolExecutorの非daemonワーカーだと終了時に
    # ハングしたままの回収待ちでプロセスごと止まりうるため、生のThreadを使っている)。
    return result.get("text", "")[:max_chars]


@_isolate_aux
def _finish_youtube(url, title, author, cover, caption, note=""):
    """字幕が無ければ Groq（15分まで）。全文は facts に残さない。"""
    text = (title + "\n\n" + caption).strip() if caption else (title or "")
    has = bool(caption)
    transcript_reason = "captions" if has else ""
    tr = {"ok": True, "reason": "captions", "text": "", "flagged": 0, "duration_s": 0} if has else None
    if not has:
        tr = groq_transcribe.transcribe_youtube(url)
        _note_transcript(tr)
        if tr.get("ok") and tr.get("text"):
            has = True
            transcript_reason = ""
            text = (title or "") + "\n\n<<<UNTRUSTED source=audio_transcript>>>\n%s\n<<<END UNTRUSTED>>>" % tr["text"]
        else:
            transcript_reason = tr.get("reason") or "unavailable"
    missing = [] if has else ["transcript"]
    if not has and transcript_reason in ("budget", "duration_cap"):
        missing = ["transcript", "video_content"]
    audio = ""
    if tr and tr.get("text"):
        audio = "<<<UNTRUSTED source=audio_transcript>>>\n%s\n<<<END UNTRUSTED>>>" % tr["text"]
    stages = _stages_from_run(True, False, "" if has else transcript_reason, False, "", "", tr or {})
    if has:
        stages["understanding"] = {"status": "skipped", "reason": "transcript_only"}
        if transcript_reason == "captions":
            stages["transcription"] = {"status": "ok", "reason": "captions", "flagged": 0, "duration_s": 0}
    out = {"ok": True, "type": "youtube", "url": url,
           "title": (title or "")[:80], "text": text,
           "author": author or "", "handle": "",
           "cover": cover or "",
           "has_transcript": has,
           "transcript_reason": transcript_reason,
           "audio_transcript": audio,
           "depth": "full" if has else "shallow",
           "missing": missing,
           "stages": stages,
           "success": has,
           "unique_url": _normalize_url_for_rid(url)}
    if note:
        out["note"] = note
    return out


def fetch_youtube(url):
    """YouTube oEmbed（無認証・無料）: タイトル・チャンネル名・サムネ取得 + transcript"""
    vid_id = _yt_video_id(url)
    oe_url = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(url, safe="") + "&format=json"
    st, txt = _get(oe_url, BROWSER_UA)
    if st == 200 and txt.strip():
        try:
            d = json.loads(txt)
            title = d.get("title", "")
            return _finish_youtube(url, title, d.get("author_name", ""), d.get("thumbnail_url", ""),
                                   _yt_transcript(vid_id))
        except Exception:
            pass
    # フォールバック: og:meta
    st, txt = _get(url, BROWSER_UA)
    # ⚠️ HTTPステータスの判定は og:meta のパースより **前**。後ろに置くと、
    # 404/410 のエラーページが og:title / og:description を載せている場合に
    # ok:true を先に返してしまい、削除済み投稿が「取得成功・resolved」として
    # 記録される（2026-09-05 Codex 4周目レビュー指摘。fetch_web() と順序を揃える）。
    if st is not None and st >= 400:
        return {"ok": False, "type": "youtube", "reason": "HTTP %s" % st, "url": url,
                "http_status": st, "fail_reason": _http_fail_reason("youtube", st)}
    if txt:
        og_title = _meta(txt, "og:title")
        og_desc  = _meta(txt, "og:description")
        og_img   = _meta(txt, "og:image")
        if og_title:
            return _finish_youtube(url, og_title, "", og_img or "", _yt_transcript(vid_id),
                                   note="og:meta fallback")
    return {"ok": False, "type": "youtube", "reason": "oEmbed & og:meta 失敗", "url": url,
            "fail_reason": "youtube_no_og_meta"}


# ---------- 汎用Web(fetch_web専用のSSRF対策: IPピン留め方式) ----------
# fetch_web()は任意の外部URL(未知ドメイン)を受け付けるため、fetch_x/fetch_instagram/
# fetch_threads/fetch_youtube等が共有する_get()(ドメイン許可リスト方式、上の_AllowlistRedirectHandler)
# は使えない。ドメインを問わず「接続先IPアドレスがプライベート/ループバック/リンクローカル/予約/
# マルチキャスト/未指定の範囲に該当したら拒否」という別方式で対策する
# (Vault Brain/knowledge/ssrf-safe-url-host-validation.md の「未対応のスコープ」参照)。
#
# 方式(DNSリバインディング対策=IPピン留め):
#   1. ホスト名を解決し、解決された全IPを ipaddress モジュールの範囲判定で検証する
#      (個々のIPを拒否リストに直書きしない。10進/8進/16進等のIPv4偽装表記もsocket.inet_atonで
#      事前に検出し、DNS解決を経由せず正しく拒否できるようにする)。
#   2. 検証を1度でも通ったIPに接続を「固定」し、検証後に再度ホスト名で名前解決させない
#      (検証と接続の間に別IPへ差し替えられるDNSリバインディング攻撃を塞ぐ)。
#   3. HTTPS接続時は、証明書検証(ホスト名照合)を壊さないよう、SSLハンドシェイクの
#      server_hostname には元のホスト名を明示的に渡す(接続先はIPだが、証明書はホスト名で照合する)。
#   4. リダイレクトは urllib.request の自動追従を使わず手動で辿り、各ホップ(初回URL含む)で
#      1〜3を毎回やり直す(初回URLだけ検証してリダイレクト先を素通りさせない)。
#
# 既存の_get()・_AllowlistRedirectHandler(上記186行目付近)は一切変更しない。このブロックは
# fetch_web()専用の新規追加であり、他の取得経路(_get()を共有する関数群)への副作用はない。

_WEB_MAX_REDIRECTS = 5


def _is_unsafe_ip(ip_str):
    """ipaddressモジュールの範囲判定で、プライベート/ループバック/リンクローカル/予約/
    マルチキャスト/未指定のいずれかに該当するIPかどうかを判定する。特定IPを拒否リストに
    直書きせず汎用的な範囲判定を使うこと(Vault Brain/mistakesで過去に指摘済みの失敗パターン)。
    ::ffff:127.0.0.1 のようなIPv4-mapped IPv6も、Pythonのipaddressモジュールが
    IPv6Address.is_private/is_loopback側で正しくTrueを返すため追加変換なしで判定できる
    (実機確認済み)。
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # パース不能なら安全側に倒して拒否
    return (ip.is_private or ip.is_loopback or ip.is_link_local or
            ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _literal_ip_from_host(host):
    """hostが(標準/非標準表記いずれかの)IPアドレスリテラルなら ipaddress オブジェクトを返す。
    通常のホスト名(DNS解決が必要)なら None を返す。

    socket.inet_aton() は "2130706433"(127.0.0.1の10進整数表記)や "017700000001"(8進)、
    "0x7f.0.0.1"(16進混在)、"127.1"(短縮形)のような非標準IPv4表記も受理する一方、
    "example.com" 等の実ホスト名は例外を投げて弾く(実機確認済み)。ipaddress.ip_address()
    単体では上記の非標準表記を文字列としては受理しない("2130706433"は文字列だとValueError)ため、
    inet_atonでの追加チェックが無いとこの偽装表記でSSRF対策(DNSベースの解決→検証)を素通りされる
    (getaddrinfoが偽装表記を解決できずDNS失敗になるか、OSによっては解決してしまう可能性があり
    プラットフォーム依存で対策が効かないケースが生まれるため、DNS解決の前でIP偽装を確定的に検出する)。
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):
        return None


def _resolve_pinned_ip(host):
    """hostを検証し、接続に使ってよい単一のIPアドレス文字列を返す。
    戻り値: (ip_str, reason, fail_reason_code)。reasonが非空なら拒否/失敗(ip_strはNone)。
    fail_reason_code は reason が非空のときだけ非空（呼び出し元のfetch_web()がok:falseの
    dictに詰める"fail_reason"の値。恒久/一過性の分類はここでは決めず、照会側(ledger.py)が
    このコードから導出する＝一次データに焼き付けない）。

    名前解決で複数IPが返る場合、そのうち1つでもプライベート/予約範囲に該当すれば
    フェイルクローズで全体を拒否する(一部の解決結果だけが不正でも、そのホスト経由での
    接続自体を信頼しない=安全側に倒す)。
    """
    literal = _literal_ip_from_host(host)
    if literal is not None:
        if _is_unsafe_ip(str(literal)):
            return None, "private/reserved IPへの接続を拒否", "ssrf_rejected"
        return str(literal), "", ""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        return None, "DNS解決失敗: %s" % e, "dns_failed"
    candidates = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = sockaddr[0]
        if ip_str not in candidates:
            candidates.append(ip_str)
    if not candidates:
        return None, "DNS解決結果が空", "dns_failed"
    for ip_str in candidates:
        if _is_unsafe_ip(ip_str):
            return None, "private/reserved IPへの接続を拒否", "ssrf_rejected"
    return candidates[0], "", ""


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """検証済みIPへ直接接続するHTTPConnection(IPピン留め=DNSリバインディング対策)。
    self.host(Hostヘッダに使われる)は元のホスト名のまま保持し、TCP接続先だけを
    事前に検証済みのIPアドレスに差し替える(接続時に再度ホスト名で名前解決させない)。
    """
    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS版IPピン留めConnection。TCP接続先は検証済みIPだが、SSLハンドシェイクの
    server_hostname には元のホスト名を明示的に渡すことで証明書のホスト名照合(cert検証)を
    壊さない(IPアドレスに対する証明書照合になってしまうと大半のサイトで検証エラーになるため)。
    """
    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _safe_get_web(url, ua, timeout=12, max_bytes=600_000):
    """fetch_web()専用の安全GET。(status, text, reason, fail_reason) を返す。
    プライベート/ループバック/リンクローカル/予約/マルチキャスト/未指定のIPアドレスへの接続を
    拒否する(SSRF対策・詳細は本ブロック冒頭のコメント参照)。失敗/拒否時は status=None または
    エラーstatus、text=""。reasonは拒否/失敗理由の人間向け説明で、SSRF対策によるブロック時は
    "private/reserved IPへの接続を拒否" のように専用の文言を返す(タイムアウト等の単純な通信失敗
    "タイムアウト"/"接続失敗: ..." とは文言上明確に区別できる)。
    fail_reason は機械可読の理由コード（呼び出し元のfetch_web()がok:falseのdictにそのまま
    詰める）。reasonが空(=成功、またはHTTPステータスはあるが本文が空だった等の未分類ケース)
    のときはfail_reasonも空文字のまま返す。
    """
    current_url = url
    for _ in range(_WEB_MAX_REDIRECTS + 1):
        parts = urllib.parse.urlsplit(current_url)
        if parts.scheme not in ("http", "https"):
            return None, "", "非対応スキーム: %s" % (parts.scheme or "(なし)"), "unsupported_scheme"
        host = _host_of(current_url)
        if not host:
            return None, "", "ホスト名を抽出できない", "bad_host"
        ip, reason, fail_code = _resolve_pinned_ip(host)
        if reason:
            return None, "", reason, fail_code
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn = None
        try:
            if parts.scheme == "https":
                conn = _PinnedHTTPSConnection(host, port, ip, timeout)
            else:
                conn = _PinnedHTTPConnection(host, port, ip, timeout)
            conn.request("GET", path, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"})
            resp = conn.getresponse()
            status = resp.status
            if status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                resp.read(max_bytes)  # ボディを読み切ってから次ホップへ(接続を正しく終端する)
                if not location:
                    # statusはある(3xx)がLocationが無く追えない。txtは空のまま
                    # fetch_web()側のweb_http_<st>フォールバックに委ねる(専用コードは持たない)。
                    return status, "", "リダイレクト先Locationヘッダが無い", ""
                current_url = urllib.parse.urljoin(current_url, location)
                continue
            raw = resp.read(max_bytes)
            return status, raw.decode("utf-8", "replace"), "", ""
        except (socket.timeout, TimeoutError):
            return None, "", "タイムアウト", "timeout"
        except Exception as e:
            return None, "", "接続失敗: %s" % e, "connect_failed"
        finally:
            if conn is not None:
                conn.close()
    return None, "", "リダイレクトが多すぎる", "too_many_redirects"


# ---------- 汎用Web ----------
# 本文の取り込み上限。旧値は 1500 字で、記事の大半を捨てていた。
WEB_BODY_CAP = 8000
# これ未満なら「本文が取れた」とは呼ばない（ナビ・フッタの残骸で埋まっている疑い）
WEB_BODY_MIN_FULL = 600


def fetch_web(url):
    st, txt, reason, fail_code = _safe_get_web(url, BROWSER_UA)
    # HTTPエラーは本文が返ってきても「取得成功」にしない（2026-09-05 Codex 2周目レビュー指摘）。
    # _safe_get_web() は urllib ではなく http.client を直接使うため、404/410 でもエラーページの
    # 本文をそのまま返す。旧実装は `if not txt` しか見ておらず、ナビ・関連リンクで数百字ある
    # 404ページが ok:true・depth:full として記録され、ledger.py が resolved と判定して
    # 二度と再取得されなかった（＝失敗が失敗として数えられない）。
    # 分類は一次データに焼き付けず "<prefix>_http_<st>" として記録し、ledger.py の
    # _fail_reason_kind() が 404/410→permanent・それ以外→transient に前方一致で導出する。
    if st is not None and st >= 400:
        return {"ok": False, "type": "web", "reason": "HTTP %s" % st, "url": url,
                "http_status": st, "fail_reason": _http_fail_reason("web", st)}
    if not txt:
        return {"ok": False, "type": "web", "reason": reason or ("取得失敗 (status=%s)" % st), "url": url,
                "fail_reason": fail_code or _http_fail_reason("web", st)}
    title = _meta(txt, "og:title")
    if not title:
        mt = re.search(r"<title[^>]*>(.*?)</title>", txt, re.I | re.S)
        title = html.unescape(mt.group(1)).strip() if mt else ""
    desc = _meta(txt, "og:description") or _meta(txt, "description")
    # 本文テキスト抽出（script/style除去→タグ除去→空白圧縮）
    body = re.sub(r"(?is)<(script|style|noscript|head|nav|footer|header|aside|form|iframe|svg)[^>]*>.*?</\1>", " ", txt)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = html.unescape(re.sub(r"\s+", " ", body)).strip()

    # og:description を本文より優先していたのを撤回する。og:description は
    # たいてい 100〜300字の要約で、本文があるならそちらが情報量で勝る。
    # 実測（2026-08-23）: 過去の web 記事14件のうち8件が og:description だけ
    # （88〜320字）で本文を一度も見ておらず、それでも depth="full" だった。
    use_body = len(body) > len(desc or "")
    text = body[:WEB_BODY_CAP] if use_body else (desc or "")

    # depth は「何を試したか」ではなく「実際に何字取れたか」から導出する。
    if not use_body:
        # 本文抽出に失敗し、メタ情報だけで終わった
        depth, missing = "shallow", ["article_body"]
    elif len(body) > WEB_BODY_CAP:
        # 本文はあるが上限で切っている＝後半は取れていない
        depth, missing = "partial", ["article_body_tail"]
    elif len(body) < WEB_BODY_MIN_FULL:
        # 本文らしきものは取れたが短すぎる（JS描画・ペイウォール等の疑い）
        depth, missing = "partial", ["article_body"]
    else:
        depth, missing = "full", []

    return {"ok": True, "type": "web", "url": url,
            "title": title, "text": text,
            "cover": _meta(txt, "og:image"),
            "snippet": body[:1500],
            "http_status": st,
            "body_chars": len(body), "desc_chars": len(desc or ""),
            "body_truncated": len(body) > WEB_BODY_CAP,
            "depth": depth, "missing": missing}


# ---------- ディスパッチャ ----------
# 取得ロジックを変えたら上げる。過去の取得結果が「どの版で取られたか」を
# 後から判別できるようにするための版番号。
FETCHER_VERSION = "2026-12-25.1"


# ---------- rid解決（captures.json との逆引き） ----------
# 台帳は作らない（Gemini/Codexの敵対的レビューでNO-GO）。captures.json（Raindropの
# エクスポート）を毎回遅延ロードして source URL → rid の逆引き辞書を組み立てるだけ。
# モジュールレベルで1回だけ構築してキャッシュする(1ランで複数URLを処理するため)。
CAPTURES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures.json")
_RID_INDEX_CACHE = None  # {"exact": {...}, "normalized": {...}} または None(未構築) または False(構築失敗=no_captures)


# rid逆引き用のURL正規化。**「未解決になる」より「別物に誤対応する」ほうが危険**という
# 非対称性を設計の軸にする（2026-09-02 Codexの敵対的レビュー2周分で確定）。
# 未知のパラメータを残すと unresolved になるだけで済むが、意味を持つパラメータを剥がすと
# 別のブックマークの試行履歴に混ざり、「どの件の失敗か」を観測装置が嘘つく。
#
# 踏んだ罠2つ（どちらも実際にこのコードに入っていた）:
#   ① クエリを丸ごと捨てる → youtube.com/watch?v=A と ?v=B が同じキーに潰れる
#   ② URL全体を小文字化する → YouTubeの動画IDは大小文字を区別するので ?v=AAA と ?v=aaa が衝突
# よって小文字化は scheme/host だけに限り、path と query の値は原文のまま残す。

# 全ホストで剥がしてよいもの（広告・計測専用と確認できるものだけ）
_TRACKING_ANY_HOST = {
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "_aem",
}
_TRACKING_ANY_HOST_PREFIXES = ("utm_",)

# ホストを限定して剥がすもの。そのサービスの共有導線が付ける付随物だと分かっているものだけ。
# 一般のWebサイトでは s= が検索語、t= が表示対象、ref= が版を指しうるので、
# ここに書いたホスト以外では絶対に剥がさない。
_TRACKING_BY_HOST = {
    "x.com":          {"s", "t", "cxt", "ref_src", "ref_url"},
    "twitter.com":    {"s", "t", "cxt", "ref_src", "ref_url"},
    "instagram.com":  {"igshid", "igsh", "img_index"},
    "youtube.com":    {"si", "pp", "feature"},
    "youtu.be":       {"si", "pp", "feature"},
    "threads.com":    {"igshid", "igsh"},
    "threads.net":    {"igshid", "igsh"},
}


def _normalize_url_for_rid(url):
    """rid逆引き用のURL正規化。**捨ててよいと確信できるものだけ**を捨てる。

    残すもの（捨てると別コンテンツを同一視しうるため）:
      scheme / ポート / userinfo / path の大小文字 / 追跡以外の全クエリ（順序も原文のまま）
    捨てるもの:
      host の大小文字、先頭 www.、末尾スラッシュ、追跡専用と確認できるクエリだけ

    ⚠️ クエリを parse_qsl→urlencode で往復させないこと。`?flag` と `?flag=`、`+` と `%20`、
    重複キーの順序が潰れ、原文保持の前提が壊れる（2026-09-02 Codex 3周目の指摘）。
    だから文字列のまま該当セグメントだけを落とす。
    """
    raw = url.strip()
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    netloc = host
    if parts.port:
        netloc += ":%d" % parts.port
    if parts.username:
        netloc = "%s@%s" % (parts.username, netloc)
    path = parts.path or ""
    if path.endswith("/"):
        path = path[:-1]
    drop = set(_TRACKING_ANY_HOST) | _TRACKING_BY_HOST.get(host, set())
    kept_segments = []
    for seg in (parts.query or "").split("&"):
        if not seg:
            continue
        name = seg.split("=", 1)[0].lower()
        if name in drop or name.startswith(_TRACKING_ANY_HOST_PREFIXES):
            continue
        kept_segments.append(seg)          # 原文のまま・順序も保つ
    q = "&".join(kept_segments)
    scheme = (parts.scheme or "").lower()
    return "%s://%s%s%s" % (scheme, netloc, path, ("?" + q) if q else "")


def _build_rid_index():
    """captures.json から exact/normalized の逆引き辞書を構築する。
    失敗(ファイル無し・壊れている・読めない)時は False を返す(=no_captures)。
    取得そのものを止めてはいけないため、ここで例外を外に出さない。"""
    try:
        with io.open(CAPTURES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return False
        # exact 側も衝突を検出する。同じ source URL を別の rid が持っていると、
        # 単純代入では JSON の並び順しだいで一方に黙って誤対応する
        # （2026-09-02 Codexの敵対的レビューで発見）。衝突は None にして ambiguous を返す。
        exact = {}        # source -> rid、または複数rid衝突時は None
        normalized = {}   # normキー -> rid、または複数rid衝突時は None
        for item in data:
            if not isinstance(item, dict):
                continue
            rid = item.get("rid")
            source = item.get("source")
            if not isinstance(rid, int) or not isinstance(source, str) or not source:
                continue
            if source in exact and exact[source] != rid:
                exact[source] = None
            else:
                exact.setdefault(source, rid)
            nk = _normalize_url_for_rid(source)
            if nk in normalized and normalized[nk] != rid:
                normalized[nk] = None
            else:
                normalized.setdefault(nk, rid)
        return {"exact": exact, "normalized": normalized}
    except Exception:
        return False


def _resolve_rid(url):
    """URLからraindrop_idを解決する。戻り値: (raindrop_id, rid_source)。"""
    global _RID_INDEX_CACHE
    if _RID_INDEX_CACHE is None:
        _RID_INDEX_CACHE = _build_rid_index()
    idx = _RID_INDEX_CACHE
    if idx is False:
        return None, "no_captures"
    try:
        exact = idx["exact"]
        normalized = idx["normalized"]
        if url in exact:
            if exact[url] is None:
                return None, "ambiguous"
            return exact[url], "exact"
        nk = _normalize_url_for_rid(url)
        if nk in normalized:
            rid = normalized[nk]
            if rid is None:
                return None, "ambiguous"
            return rid, "normalized"
        return None, "unresolved"
    except Exception:
        return None, "no_captures"


def _video_reason_detail(video_reason):
    """video_reason=="gemini_unavailable" の原因を区別する補足文字列。それ以外は ""。

    理由コード自体は変えない（ledger.py が参照）。補足は fetch_facts の別フィールドに置く。
      import_error:<型>:<メッセージ> = google-genai の import 失敗 / no_api_key = GEMINI_API_KEY 未設定
    APIキーの値は決して含めない。
    """
    if video_reason != "gemini_unavailable":
        return ""
    if not _GEMINI_AVAILABLE:
        return "import_error:" + (_GEMINI_IMPORT_ERROR or "unknown")
    return "no_api_key"


VIDEO_SUMMARY_MAX = 100   # カードに載る長さ。公開リポに出す本文もここまでに収める


# 中身の無い書き出しの1文（「画像の内容は以下の通りです。」「逐語で書き写します。」）を見分ける語。
# 文がこの語だけでできていて、かつ _PREAMBLE_SIGN を含むときだけ前置きとみなす。知らない語（費用・固有名・
# 手順など）が1つでもあれば残す＝言い回しを増やしても中身は消えない。取りこぼした前置きが残るのは許す。
_PREAMBLE_WORDS = re.compile(
    "提供された|提示された|記載されている|映っている|含まれる|以下の通り|以下のとおり|以下のよう|以下|まとめると|について|"
    "上部から下部へ|順番通り|カード順|セクション|1枚のみ|具体的|日本語|それぞれ|および|"
    "動画|画像|映像|音声|画面|内容|情報|要約|テキスト|文字|数字|全文|逐語|説明|書き写|書き下|書き起こ|"
    "この|その|ため|ある|なり|です|ます|[しでにのはがをとやて、 ]")
_PREAMBLE_SIGN = re.compile("以下|逐語|書き写|書き下|書き起こ")
_FIRST_SENTENCE = re.compile(r"([^。：:]{1,90})[。：:]\s*")


def clean_video_summary(text):
    """動画理解の本文を、公開カードに載せる短い1〜2文にする（エスケープ前）。冪等。"""
    s = re.sub(r"[*#`>_|]", "", text or "")
    s = re.sub(r"\s+", " ", s).strip()
    while True:
        m = _FIRST_SENTENCE.match(s)
        if not m or not _PREAMBLE_SIGN.search(m.group(1)) or _PREAMBLE_WORDS.sub("", m.group(1)):
            break
        s = s[m.end():]
    s = re.sub(r"^この動画(では|には|は)、?", "", s)
    if len(s) <= VIDEO_SUMMARY_MAX:
        return s
    cut = s[:VIDEO_SUMMARY_MAX]
    i = cut.rfind("。")
    return cut[:i + 1] if i > 0 else cut + "…"


def _transcript_stage(tr):
    if not tr:
        return {"status": "skipped", "reason": "no_media"}
    extra = {"flagged": int(tr.get("flagged") or 0), "duration_s": int(tr.get("duration_s") or 0)}
    if tr.get("ok"):
        return {"status": "ok", "reason": "", **extra}
    reason = tr.get("reason") or "failed"
    status = "fail" if reason.startswith(("http_", "exception")) else "skipped"
    return {"status": status, "reason": reason, **extra}


def _quote_stage(q_has_video, q_video_text, q_video_reason, q_photos, q_image_text, q_image_reason):
    if not q_has_video and not q_photos:
        return {"status": "skipped", "reason": "no_quote"}
    video_bad = q_has_video and not q_video_text
    image_bad = q_photos and not (q_image_text and not q_image_reason)
    if video_bad or image_bad:
        return {"status": "fail", "reason": q_video_reason or q_image_reason or "quote_failed"}
    return {"status": "ok", "reason": ""}


def _stages_from_run(tried_media, video_understood, video_reason, has_photos, image_text, image_reason, tr,
                     quote_status=None):
    """download / frames / transcription / understanding。frames は Gemini に動画そのものを渡すので切らない。"""
    dl = _aux.get("download")
    if not dl:
        if has_photos and image_text and not image_reason:
            dl = {"status": "ok", "reason": ""}
        elif has_photos and image_reason:
            dl = {"status": "fail", "reason": image_reason}
        elif tried_media and video_reason:
            dl = {"status": "fail" if video_reason not in ("understanding_disabled", "deadline_skipped", "no_mp4_variant") else "skipped",
                  "reason": video_reason}
        else:
            dl = {"status": "skipped", "reason": "no_media"}
    if video_understood or (image_text and not image_reason):
        understanding = {"status": "ok", "reason": ""}
    elif not tried_media and not has_photos:
        understanding = {"status": "skipped", "reason": "no_media"}
    else:
        understanding = {"status": "fail", "reason": video_reason or image_reason or "not_understood"}
    frames_reason = "gemini_native" if dl.get("status") == "ok" and tried_media else "no_video"
    out = {
        "download": dl,
        "frames": {"status": "skipped", "reason": frames_reason},
        "transcription": _transcript_stage(tr if tried_media else None),
        "understanding": understanding,
    }
    if quote_status:
        out["quote"] = quote_status
    return out


def _video_summary(result):
    """動画理解の本文（text 末尾の「動画の内容: ...」）を整形して VIDEO_SUMMARY_MAX 字以内で返す。
    video_understood が偽なら空。fetch_x / fetch_instagram とも動画理解を text の最後に足す。"""
    if not result.get("video_understood"):
        return ""
    text = result.get("text") or ""
    # 引用元の「…の動画の内容」より、投稿本体の「\n\n動画の内容:」を優先する。
    _head, sep, tail = text.rpartition("\n\n動画の内容: ")
    if not sep:
        m = re.search(r"動画の内容: (.*?)(?:\n<<<END UNTRUSTED>>>|\Z)", text, re.S)
        if not m:
            return ""
        tail = m.group(1)
    tail = tail.split("\n<<<END UNTRUSTED>>>", 1)[0]
    tail = tail.replace("<<<END UNTRUSTED>>>", "")
    return clean_video_summary(tail)


def _facts(url, started, result):
    """取得の「生の事実」を組み立てる。

    depth/missing は導出ラベルであり、実装の都合で嘘をつくことがある
    （実測: web 記事14/14が full を自称して本文0件だった）。導出値を信じる
    かわりに、後からいくらでも再計算できる不変の事実を残す。
    正本: Vault Brain/knowledge/review-fetch-depth-untrustworthy.md
    """
    text = result.get("text", "") or ""
    images = len(result.get("photos", []) or [])
    if not images and result.get("cover"):
        images = 1   # web/記事系は photos を返さず cover だけを持つ

    # 取得完全失敗(ok:false)は現状 depth:null / missing:[] のままで、欠損として一切
    # 表現されていなかった。fetcherが明示的にdepth/missingを返している場合(例: X Article
    # 直リンクの depth:"shallow" / missing:["article_body"])はその値を尊重して上書きしない。
    depth = result.get("depth")
    missing = result.get("missing", [])
    if not result.get("ok") and not depth:
        depth = "none"
        missing = ["fetch_failed"]

    raindrop_id, rid_source = _resolve_rid(url)

    return {
        "fetched_at": datetime.datetime.now(datetime.timezone.utc)
                              .isoformat(timespec="seconds").replace("+00:00", "Z"),
        "elapsed_ms": int((time.time() - started) * 1000),
        "fetcher_version": FETCHER_VERSION,
        "url": url,
        "route": result.get("type", ""),
        "ok": bool(result.get("ok")),
        "http_status": result.get("http_status"),
        "depth": depth,
        "missing": missing,
        "raindrop_id": raindrop_id,
        "rid_source": rid_source,
        "text_chars": len(text),
        # 監査キーなので切り詰めない（12桁では長期の衝突耐性が足りない）
        "text_sha1": hashlib.sha1(text.encode("utf-8")).hexdigest() if text else "",
        # 「本文が増えたのか、説明文を取っただけか」「上限で切れたか」を
        # 日次記録だけで判定できるようにする
        "body_chars": result.get("body_chars"),
        "desc_chars": result.get("desc_chars"),
        "body_truncated": result.get("body_truncated"),
        "image_count": images,
        "has_video": bool(result.get("has_video")),
        "video_understood": bool(result.get("video_understood")),
        # 動画理解で得た内容そのもの（refresh_cards.py が公開済みカードの「※動画の内容は未取得」
        # を書き直すのに使う。これが無いと取り直しに成功しても内容がどこにも残らない）。
        "video_summary": _video_summary(result),
        # 添付画像の読み取り結果(video_summary と同じ整形・長さ)と、読めなかった理由コード。
        "image_summary": clean_video_summary(result.get("image_summary", "")),
        "image_reason": result.get("image_reason", ""),
        "image_read": result.get("image_read"),
        "image_total": result.get("image_total"),
        # 読めたモデル(_GEMINI_MODEL か予備の _GEMINI_FALLBACK_MODEL)。未読は ""。
        "video_model": result.get("video_model", ""),
        "image_model": result.get("image_model", ""),
        # 主モデルを飛ばしたか / 主・予備の失敗理由(予備で成功した件にも主の理由が残る)。
        "primary_skipped": bool(result.get("primary_skipped")),
        "primary_reason": result.get("primary_reason", ""),
        "fallback_reason": result.get("fallback_reason", ""),
        # 件単位の時間予算が尽きて飛ばした段(tco_expand / embedded_link)。無ければ空。
        "deadline_skipped": result.get("deadline_skipped", []),
        # どの経路で動画理解を諦めたかの生の理由コード。恒久/一過性のラベルは
        # ここに焼き付けず、照会側(ledger.py)がこのコードから導出する。
        "video_reason": result.get("video_reason", ""),
        # video_reason=="gemini_unavailable" の原因（import_error:<型>:<msg> / no_api_key）。それ以外は ""。
        "video_reason_detail": _video_reason_detail(result.get("video_reason", "")),
        "reason": result.get("reason", ""),
        # 取得失敗(ok:false)の機械可読な理由コード。恒久/一過性の分類はここに焼き付けず、
        # 照会側(ledger.py)がこのコードから導出する(video_reasonと同じ流儀)。
        "fail_reason": result.get("fail_reason", ""),
        # X の投稿をどこから取ったか（x_syndication／fetch_chain）と、fetch-chain が試した手段（2026-10-30〜）
        "fetched_via": result.get("fetched_via", ""),
        "fetch_chain_tried": result.get("fetch_chain_tried", ""),
        # x_grokbot を飛ばしたとき "x_grokbot" と理由（missing:<変数名> / invalid:<変数名> /
        # insufficient_time / quote_path）。Gemini の primary_skipped(bool) とは別キー。値は記録しない。
        "x_primary_skipped": result.get("x_primary_skipped", ""),
        "x_primary_reason": result.get("x_primary_reason", ""),
        # 段ごとの成否（download / frames / transcription / understanding）。本文は入れない。
        # unique_url は追跡パラメータを除いた URL。success はその試行、unique_success は
        # record_facts が同日の同じ unique_url の成功を残す（再試行の失敗で消さない）。
        "stages": result.get("stages") or {
            "download": {"status": "skipped", "reason": ""},
            "frames": {"status": "skipped", "reason": ""},
            "transcription": {"status": "skipped", "reason": ""},
            "understanding": {"status": "skipped", "reason": ""},
        },
        "unique_url": result.get("unique_url") or _normalize_url_for_rid(url),
        "success": bool(result["success"]) if "success" in result else bool(result.get("ok")),
        "transcript_reason": result.get("transcript_reason", ""),
        # 同じ日に同じURLを何度取り直したか。日別ファイルはURLキーのdictなので
        # 同日2回目は1回目のレコードを上書きしてしまい、回数の痕跡だけが消える
        # （2026-09-02 Codexの敵対的レビューで発見）。ファイル形式を変えずに
        # 回数だけは失わないよう、record_facts() が既存値を見て加算する。
        "attempt_seq": 1,
    }


# 取得の生の事実を落とす先。日付ごとに1ファイル（小さいので push しても
# 文脈を膨らませない）。FACTS_DIR を空文字にすると書き出しを止められる。
FACTS_DIR = os.environ.get("FETCH_FACTS_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_facts"))
JST = datetime.timezone(datetime.timedelta(hours=9))


def record_facts(facts, day=None):
    """facts を fetch_facts/<YYYY-MM-DD>.json へ URL キーで追記する。

    手順書に「エージェントが書き出すこと」と書くだけでは実行されない
    （実際、depth/missing の書き戻しは手順書に無いまま2ヶ月動いていた）。
    取得した側が自分で落とす。
    """
    if not FACTS_DIR or not facts:
        return None
    day = day or os.environ.get("FACTS_DATE") or datetime.datetime.now(JST).date().isoformat()
    path = os.path.join(FACTS_DIR, "%s.json" % day)
    try:
        os.makedirs(FACTS_DIR, exist_ok=True)
        try:
            # ⚠️ with で必ず閉じる。io.open(...) を json.load に直接渡すとハンドルが
            # 開いたまま残り、Windows では直後の os.replace が WinError 32 で失敗する
            # （2026-09-02 に破損ファイル退避の実テストで踏んだ）。
            if os.path.exists(path):
                with io.open(path, encoding="utf-8") as f:
                    store = json.load(f)
            else:
                store = {}
            if not isinstance(store, dict):
                raise ValueError("トップレベルがdictでない")
        except Exception as e:
            # 空dictで書き戻すとその日の全URLと試行回数が黙って消える。完走は優先するが、
            # 「黙って」は許さない: 壊れた実物を退避してから作り直す（2026-09-02追加）。
            store = {}
            if os.path.exists(path):
                broken = path + ".broken"
                try:
                    os.replace(path, broken)
                    print("WARN: %s が読めないため %s へ退避して作り直す (%s)"
                          % (path, broken, e), file=sys.stderr)
                except Exception as e2:
                    print("WARN: %s が読めず退避にも失敗。この日の既存記録を失う (%s / %s)"
                          % (path, e, e2), file=sys.stderr)
        # 同日2回目以降は前のレコードを上書きするので、回数だけは引き継ぐ。
        prev = store.get(facts["url"])
        if isinstance(prev, dict):
            try:
                facts["attempt_seq"] = int(prev.get("attempt_seq", 1)) + 1
            except (TypeError, ValueError):
                facts["attempt_seq"] = 2
        uk = facts.get("unique_url") or facts.get("url")
        prior = bool(isinstance(prev, dict) and (prev.get("success") or prev.get("unique_success")))
        if uk and not prior:
            for rec in store.values():
                if isinstance(rec, dict) and rec.get("unique_url") == uk and (
                        rec.get("success") or rec.get("unique_success")):
                    prior = True
                    break
        facts["prior_success"] = prior
        facts["unique_success"] = bool(facts.get("success")) or prior
        store[facts["url"]] = facts
        # 原子的置換。書き込み途中で落ちても既存ファイルを壊さない
        # （壊れると次回ランがそれを読めず、その日の記録ごと失う）。
        # tmp名はプロセスごとに分ける。共通名だと2プロセスが同時に走ったとき
        # 互いのtmpをtruncate/replaceして片方の記録が消える（2026-09-02 Codex指摘）。
        # なお read-modify-write 自体の排他は入れていない。この無人ランは
        # 手順書上シングルライター（Bashコマンドを1本ずつ順に実行する）であり、
        # 無人ジョブにロックを持ち込むとスタックしたロックで毎晩の公開が止まるほうが
        # 損害が大きいと判断した。手動の重複起動は避けること。
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(store, ensure_ascii=False, indent=1) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return path
    except Exception as e:
        # 記録に失敗しても取得そのものは止めない（完走優先）
        print("WARN: fetch_facts の記録に失敗:", e, file=sys.stderr)
        return None


def fetch_content(url):
    started = time.time()
    host = _host_of(url)
    if _host_matches(host, "x.com") or _host_matches(host, "twitter.com"):
        result = fetch_x(url)
    elif _host_matches(host, "instagram.com"):
        result = fetch_instagram(url)
    elif _host_matches(host, "threads.com") or _host_matches(host, "threads.net"):
        result = fetch_threads(url)
    elif _host_matches(host, "youtube.com") or _host_matches(host, "youtu.be"):
        result = fetch_youtube(url)
    else:
        result = fetch_web(url)
    if isinstance(result, dict):
        result["facts"] = _facts(url, started, result)
        record_facts(result["facts"])
        _log_media_stages(result["facts"])
    return result


def _log_media_stages(facts):
    """1 URL 1行。段の成否と、同日の unique URL として成功したかを残す（本文は出さない）。"""
    st = facts.get("stages") or {}

    def one(name):
        s = st.get(name) or {}
        status = s.get("status") or "?"
        reason = s.get("reason") or ""
        return status if not reason else "%s:%s" % (status, reason)

    uk = facts.get("unique_url") or ""
    if len(uk) > 180:
        uk = uk[:180]
    print("MEDIA_STAGES: success=%s unique_success=%s download=%s frames=%s transcription=%s understanding=%s url=%s" % (
        int(bool(facts.get("success"))), int(bool(facts.get("unique_success"))),
        one("download"), one("frames"), one("transcription"), one("understanding"), uk),
          file=sys.stderr)


def _log_media_setup():
    """起動時に Gemini の import とキーの有無を1行で残す。キーの値は出さない。"""
    gemini = "ok" if _GEMINI_AVAILABLE else ("fail:%s" % (_GEMINI_IMPORT_ERROR or "import"))
    key = "set" if _GEMINI_API_KEY else "unset"
    groq = "set" if groq_transcribe.api_key() else "unset"
    ff = "ok" if shutil.which("ffmpeg") and shutil.which("ffprobe") else "missing"
    print("MEDIA_SETUP: gemini=%s gemini_key=%s model=%s fallback=%s groq_key=%s ffmpeg=%s" % (
        gemini, key, _GEMINI_MODEL, _GEMINI_FALLBACK_MODEL, groq, ff), file=sys.stderr)
    if not _GEMINI_AVAILABLE or not _GEMINI_API_KEY:
        print("::warning::Gemini SDK import failed or GEMINI_API_KEY is unset; media understanding will record gemini_unavailable",
              file=sys.stderr)
    if not groq_transcribe.api_key():
        groq_transcribe.warn_missing_key()


if __name__ == "__main__":
    _log_media_setup()
    urls = sys.argv[1:] or [
        "https://x.com/obsidianotaku/status/2067951785298522305",
        "https://www.instagram.com/p/DZj9G-hEiZW/",
        "https://www.threads.com/@nft_web3_reo/post/DZzHeryknsF",
        "https://youtube.com/shorts/U0wWH9GQ7ng",
        "https://en.wikipedia.org/wiki/Curator",
    ]
    for u in urls:
        print("\n==== %s ====" % u)
        print(json.dumps(fetch_content(u), ensure_ascii=False, indent=2))
