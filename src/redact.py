"""
redact.py - 保存の前に、鍵や暗証にあたる文字列を伏せるモジュール（2026-11-30）

会話には APIキー・トークン・パスワードが貼られることがあり、DB は暗号化していない。
そこで、形から鍵だと分かるものだけを [伏せ字] に置き換えてから保存する。

方針：
- 普通の文を壊さないことを優先し、形がはっきりしたものだけを対象にする。
  形から分からない鍵（短い合言葉など）は伏せられない。
- どこに鍵があったかは分かるように、前後の文と項目名は残す。
- 語の境目の判定に、正規表現の語境界を使わない。Python の語境界は日本語の文字も
  「語の文字」と見るので、「鍵はsk-...」のように日本語が直前にあると素通りする。
  代わりに「直前が英数字でない」で見る。
- 繰り返しには上限を付け、起点を絞る。毎ターン会話の全文に当てるので、
  長い文字列で時間が二乗に伸びる形（先頭があいまいな繰り返し）を書かない。
"""

import re

MASK = "[伏せ字]"

# 直前が英数字でないこと（下線・日本語・括弧の直後は可）。
# JSON の文字列の中では、改行やタブが \n・\t という2文字で書かれる。その n や t は英字だが語の途中ではない
_B = r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))"

# 秘密鍵のブロック
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_MAX = 20000
# 鍵の本体らしい並び（「BEGIN の行で始まり、END の行で終わる」という説明文を残すための見分け）
_PEM_BODY = re.compile(r"[A-Za-z0-9+/=]{16,}|^[\s>|#*'\",\\nr]{0,20}[A-Za-z0-9+/=]{1,64}[\s>|#*'\",\\nr]{0,20}$")
# END が無い（途中で切れた）時に、BEGIN の後に続く本体の行。行頭の字下げ・行番号・引用や注釈の記号、
# 改行が \n や <br> と書かれた物も認める
_PEM_SEP = r"(?:[\s>\"',|#*]|//|\+(?=\s)|\\{1,4}[rn]|<br ?/?>|\d{1,6}[\t→:|])"
_PEM_REST = re.compile(
    r"(?:\s{1,4}(?:Proc-Type|DEK-Info|Version|Comment): [^\n]{1,200})*"
    r"(?:" + _PEM_SEP + r"{0,40}(?:- )?[A-Za-z0-9+/=]{16,})+"
)

# sk- で始まる鍵（Anthropic / OpenAI など）。
# ハイフンつなぎの普通の名前と形が重なるので、_mask_sk で見分ける
_SK = re.compile(_B + r"sk-[A-Za-z0-9_\-]{20,}")
_SK_ISSUER = re.compile(r"sk-(?:ant|proj|svcacct|admin|or)-")
_SK_RANDOM = re.compile(r"[A-Za-z0-9]{16,}")

# 値そのものの形から鍵と分かるもの（丸ごと伏せる）
_WHOLE = [
    # Stripe・Clerk（sk_live_ / rk_test_ など）と Webhook の署名鍵
    re.compile(_B + r"[sr]k_(?:live|test)_[A-Za-z0-9]{10,}"),
    re.compile(_B + r"whsec_[A-Za-z0-9+/=]{16,}"),
    # GitHub
    re.compile(_B + r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(_B + r"github_pat_[A-Za-z0-9_]{30,}"),
    # AWS・Google・Slack・Hugging Face・npm・xAI・SendGrid
    re.compile(_B + r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
    re.compile(_B + r"AIza[A-Za-z0-9_\-]{35}"),
    re.compile(_B + r"xox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(_B + r"hf_[A-Za-z0-9]{30,}"),
    re.compile(_B + r"npm_[A-Za-z0-9]{30,}"),
    re.compile(_B + r"xai-[A-Za-z0-9]{30,}"),
    re.compile(_B + r"SG\.[A-Za-z0-9_\-]{16,256}\.[A-Za-z0-9_\-]{16,}"),
    # JWT（三つの部分が . でつながる）
    re.compile(_B + r"eyJ[A-Za-z0-9_\-]{8,2048}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
]

# 接続文字列の user:pass@host。「://利用者:」までを起点にし、値の終わりは _redact_urls が決める
# 利用者の文字は限らない。鍵の形の利用者（s3://AKIA…:秘密鍵@）は、先に [伏せ字] に変わっている
_URL_HEAD = re.compile("://[^\\s:/@\"'`]{0,128}:")
# URL に書けない文字。ここで値の範囲を打ち切る（後ろの日本語の文にある @ まで伸びないように）
_URL_STOP = re.compile("[\\s\"'`\x80-\U0010ffff]")
_URL_MAX = 1024
# 「利用者:」ではないと形で分かる物は二つだけ：file://C:/… のドライブの字と、像の名前の版（nginx:1.25@sha256:…）。
# 書式の名前（s3・docker など）では決めない。s3://鍵:秘密鍵@置き場 のような書き方を見逃す
_DRIVE = re.compile(r"file://[A-Za-z]:[/\\]", re.I)
_DIGEST = re.compile(r"@sha256:[0-9a-f]{6}")

# Authorization: Bearer xxx
_BEARER = re.compile(_B + r"(Bearer\s{1,32})[A-Za-z0-9._~+/=\-]{20,}")

# 環境変数の形（NAME_SECRET=値）。普通の文の「token」を巻き込まないよう、大文字の名前に限る。
# 値が引用符で囲まれていれば、閉じる引用符までを値とみなす（空白を含むパスワード）
_ENV = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
    r"(?P<name>(?:[A-Z][A-Z0-9_]{0,100}?)?(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY)[A-Z0-9_]{0,100})"
    r"(?P<eq>\s{0,24}=\s{0,24})"
    r'(?:"(?P<dq>[^"\n]{8,256})"'
    r"|'(?P<sq>[^'\n]{8,256})'"
    "|(?P<open>[\"']?)(?P<bare>[^\\s\"'\x80-\U0010ffff]{8,}))"
)

# 日本語で書いたパスワード・暗証番号（数字を含む4字以上の英数記号だけ）
_JP_PASS = re.compile(r"((?:パスワード|暗証番号|暗証)\s{0,4}(?:は|：|:|=|＝)\s{0,4}[「『\"']?)([!-~]{4,1024})")
_DATE = re.compile(r"\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?[.,;)]*")

# 鍵そのものではなく、「ここに入れる」という印や、鍵の在りかを指している値。
# 頭だけ見て決めると、記号や関数の形で始まる本物のパスワードを逃すので、値の全体で見る
_PLACEHOLDER = re.compile(
    r"(?:<[^<>]{1,100}>"                             # <ここに鍵を入れる>
    r"|\[[^\[\]]{1,100}\]"                           # [YOUR-PASSWORD] [伏せ字]
    r"|\$\{[A-Za-z_][\w.:\-]{0,60}\}"                # ${VAR}
    r"|\$env:\w{1,60}|\$[A-Z_][A-Z0-9_]{0,60}"       # $env:VAR $VAR
    r"|\$\([^()]{1,100}\)"                           # $(cmd)
    r"|%\w{1,60}%|\{\{[^{}]{1,60}\}\}|\*{1,60})"     # %VAR% {{var}} ****
    r"[\"'`.,;:)\]}]*"
)
_REFERENCE = re.compile(
    # process.env.X・os.environ.get( など（引用符の手前で切れていることがある）
    r"(?:(?:process|os|import|Deno|Bun)\.(?:env|environ|meta|getenv)[\w.\[\]()]{0,100}"
    r"|(?:env|config|settings|self|this|System)(?:\.[A-Za-z_]{1,60}){1,5}"
    # 関数の呼び出し・添字（get_secret( ・ bcrypt(10 ・ load(x)）
    r"|[A-Za-z_.]{2,60}[(\[](?:\d{0,6}|[\w.,]{0,40}[)\]]))"
    r"[\"'`.,;:)\]}]*"
)


def _not_a_secret(value: str) -> bool:
    """値が、鍵そのものではなく印や参照なら True。"""
    return bool(_PLACEHOLDER.fullmatch(value) or _REFERENCE.fullmatch(value))


# 値だけで「関数や変数」と決めると本物を逃す形。Summer(2024) は名前が TOKEN でも疑い、
# $ABC2024 は変数の名前でもあるので、名前が PASSWORD・SECRET の時だけ疑う
_WORD_AND_DIGITS = re.compile(r"[A-Za-z_]{2,60}[(\[]\d{1,6}[)\]]?")
_DOLLAR_AND_DIGITS = re.compile(r"\$[A-Z_]*\d[A-Z0-9_]*")


# 鍵ではなく設定だと分かる名前と値。名前は下線で区切った一語ずつ見る
# （部分で見ると、ADMIN_PASSWORD の MIN や ACCOUNT_TOKEN の COUNT に当たる）。
# この例外が効くのは TOKEN の付く名前だけで、SECRET・PASSWORD・API_KEY には効かせない
_ALWAYS_SECRET = re.compile(r"SECRET|PASSWORD|PASSWD|API_?KEY")
_SETTING_WORDS = frozenset(
    "MAX MIN LIMIT LIMITS BUDGET COUNT NUM SIZE LENGTH TIMEOUT EXPIRY EXPIRES EXPIRATION TTL TOKENS".split()
)
_SETTING_VALUE = re.compile(r"(?:\d{1,12}|[a-z]{1,20}(?:[_-][a-z]{1,20}){0,4})[.,;)`]*")


def _is_setting(name: str, value: str) -> bool:
    """MAX_TOKENS=1000000 のような、鍵ではない設定なら True。"""
    return (not _ALWAYS_SECRET.search(name)
            and not _SETTING_WORDS.isdisjoint(name.split("_"))
            and _SETTING_VALUE.fullmatch(value) is not None)


def _redact_pem(text: str) -> str:
    """
    秘密鍵のブロックを伏せる。

    近くに END があれば、間に鍵の本体らしい並びがある限り、行頭の飾りや行の長さに関わらず全部伏せる。
    END が無ければ（途中で切れている）、BEGIN の後に続く本体の行だけを伏せる。
    """
    if "PRIVATE KEY" not in text:
        return text
    out = []
    done = 0
    pos = 0
    while (m := _PEM_BEGIN.search(text, pos)) is not None:
        pos = m.end()
        # 次の BEGIN を越えて END を探さない
        nxt = text.find("-----BEGIN ", pos, pos + _PEM_MAX)
        limit = nxt if nxt >= 0 else min(len(text), pos + _PEM_MAX)
        end = _PEM_END.search(text, pos, limit)
        if end is not None and _PEM_BODY.search(text[pos:end.start()]):
            stop = end.end()
        else:
            rest = _PEM_REST.match(text, pos)
            if rest is None:
                continue
            stop = rest.end()
        out += [text[done:m.start()], MASK]
        done = pos = stop
    return "".join(out) + text[done:]


def _mask_sk(m: re.Match) -> str:
    """
    発行元の印があるか、乱数らしい並びがあれば伏せる。
    残すのは、小文字の単語をつないだ名前（sk-learn-pipeline-…）のような物だけ。
    """
    text = m.group(0)
    if _SK_ISSUER.match(text):
        return MASK
    # 16字以上で数字を含む並び、20字以上の切れ目の無い並び
    for run in _SK_RANDOM.findall(text):
        if len(run) >= 20 or any(c.isdigit() for c in run):
            return MASK
    # 長くて数字の多い物も鍵とみなす（小文字と数字だけの鍵を - や _ で細かく区切った形）
    if len(text) >= 32 and sum(c.isdigit() for c in text) >= 5:
        return MASK
    # 途中に - や _ が挟まる鍵：大文字・小文字・数字が混ざっていれば鍵とみなす
    if re.search("[A-Z]", text) and re.search("[a-z]", text[3:]) and re.search("[0-9]", text):
        return MASK
    return text


def _mask_env(m: re.Match) -> str:
    """値が鍵そのものらしい時だけ伏せる。"""
    name = m.group("name")
    value = m.group("dq") or m.group("sq") or m.group("bare")
    doubtful = _WORD_AND_DIGITS.fullmatch(value) or (_ALWAYS_SECRET.search(name) and _DOLLAR_AND_DIGITS.fullmatch(value))
    if _not_a_secret(value) and not doubtful:
        return m.group(0)
    # MAX_TOKENS=1000000 や TOKEN_BUDGET=unlimited_mode のような設定値を残す。
    # 見逃しの方が害が大きいので、量や期限を表す名前の、数か小文字の単語だけに限る
    if _is_setting(name, value):
        return m.group(0)
    quote = '"' if m.group("dq") else "'" if m.group("sq") else ""
    return f"{name}{m.group('eq')}{quote or m.group('open') or ''}{MASK}{quote}"


def _mask_jp(m: re.Match) -> str:
    """日本語で書いたパスワードの値を伏せる。日付・関数の呼び出し・変数の参照は残す。"""
    value = m.group(2)
    if not any(c.isdigit() for c in value) or _not_a_secret(value) or _DATE.fullmatch(value):
        return m.group(0)
    return m.group(1) + MASK


def _password_end(span: str) -> int:
    """「パスワード@ホスト…」の並びから、パスワードの終わりの位置を返す。無ければ -1。"""
    if re.match(r"\d{1,5}(?:/|$)", span):
        return -1   # 番号だけ（:5432/db）
    first = span.find("@")
    if first < 0:
        return -1
    # パスワードに @ がそのまま入ることがあるので最後の @ を採るが、道や問い合わせの中の @ は見ない
    end = len(span)
    for c in "/?#":
        i = span.find(c, first)
        if 0 <= i < end:
            end = i
    return span.rfind("@", 0, end)


def _redact_urls(text: str) -> str:
    """接続文字列（://利用者:パスワード@ホスト）のパスワードだけを伏せる。"""
    out = []
    done = 0
    pos = 0
    while (m := _URL_HEAD.search(text, pos)) is not None:
        start = pos = m.end()
        if m.start() >= 4 and _DRIVE.match(text, m.start() - 4) and not text[max(0, m.start() - 5):m.start() - 4].isalnum():
            continue
        # 値を探す範囲：URL に書けない文字か、次の :// の手前まで
        stop = _URL_STOP.search(text, start, start + _URL_MAX)
        span = text[start:stop.start() if stop else start + _URL_MAX].split("://", 1)[0]
        # http の URL では、/ はパスワードの中よりも道の区切りであることの方がずっと多い
        http = text[max(0, m.start() - 5):m.start()].lower().endswith(("http", "https"))
        if http:
            span = span.split("/", 1)[0]
        at = _password_end(span)
        if at < 0 and not http and "@" not in span and stop and stop.group(0) in "\"'`":
            # 引用符はたいてい文字列の終わりだが、パスワードの一部のこともある。引用符を越えて @ があるか見る
            wide = re.match("[!-~]{0,%d}" % _URL_MAX, text[start:start + _URL_MAX]).group(0).split("://", 1)[0]
            q = wide[len(span):]
            if "@" in q and not re.match(r"[\"'`]\s*[,;:)\]}]", q):
                at = _password_end(wide)
        if at <= 0 or _PLACEHOLDER.fullmatch(span[:at]) or _DIGEST.match(text, start + at):
            continue
        out += [text[done:start], MASK]
        done = pos = start + at
    return "".join(out) + text[done:]


def redact(text: str) -> str:
    """鍵や暗証にあたる部分を [伏せ字] に置き換えた文を返す。"""
    if not text:
        return text
    text = _redact_pem(text)
    text = _SK.sub(_mask_sk, text)
    for pat in _WHOLE:
        text = pat.sub(MASK, text)
    text = _redact_urls(text)
    text = _BEARER.sub(lambda m: m.group(1) + MASK, text)
    text = _ENV.sub(_mask_env, text)
    return _JP_PASS.sub(_mask_jp, text)
