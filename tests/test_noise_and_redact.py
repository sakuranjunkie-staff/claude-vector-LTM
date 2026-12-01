"""
test_noise_and_redact.py - 人が打っていない文の除外・伸びた返答の更新・伏せ字のテスト（2026-11-30）
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest

from chunker import load_chunks
from redact import MASK, redact
from storage import _get_conn, init_db, save_chunks_text_only


def _u(text, ts, **kw):
    return {"type": "user", "message": {"content": text}, "timestamp": ts, "sessionId": "s1", "cwd": "C:/p", **kw}


def _a(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def _load(tmp_path, entries):
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries), encoding="utf-8")
    return load_chunks(str(p))


HUMAN = {"origin": {"kind": "human"}}


def test_notification_does_not_close_pair(tmp_path):
    """裏処理の通知は発言にならず、その後の返答は元の質問に足される"""
    c = _load(tmp_path, [
        _u("調べてくれ", "t1", **HUMAN), _a("調べている。"),
        _u("<task-notification>done</task-notification>", "t2", origin={"kind": "task-notification"}),
        _a("結果はこうだ。"),
        _u("次の質問", "t3", **HUMAN), _a("答え"),
    ])
    assert [x["user"] for x in c] == ["調べてくれ", "次の質問"]
    assert c[0]["assistant"] == "調べている。\n\n結果はこうだ。"


def test_peer_and_meta_are_system(tmp_path):
    """別のClaudeからの報告と、スキルの本文（isMeta）は発言にならない"""
    c = _load(tmp_path, [
        _u("頼みがある", "t1", **HUMAN), _a("呼んだ。"),
        _u("Another Claude session sent a message", "t2", isMeta=True, origin={"kind": "peer"}), _a("報告が来た。"),
        _u("任意の本文", "t3", isMeta=True), _a("スキルに従った。"),
    ])
    assert len(c) == 1
    assert c[0]["assistant"] == "呼んだ。\n\n報告が来た。\n\nスキルに従った。"


def test_old_transcript_without_origin(tmp_path):
    """印の無い古い記録では、書き出しで判定する"""
    c = _load(tmp_path, [
        _u("質問です", "t1"), _a("答え"),
        _u("<task-notification>x</task-notification>", "t2"), _a("続き"),
        _u("[Request interrupted by user]", "t3"),
        _u("[Request interrupted by user]\nで、こうしてくれ", "t4"), _a("分かった"),
    ])
    assert [x["timestamp"] for x in c] == ["t1", "t4"]


def test_human_quoting_notification_is_kept(tmp_path):
    """人が通知の文を貼って質問した時は、人の発言として残る"""
    c = _load(tmp_path, [_u("<task-notification> これは何だ", "t1", **HUMAN), _a("通知だ。")])
    assert len(c) == 1


def test_bare_command_closes_pair_and_drops_reply(tmp_path):
    """引数の無いコマンドは組を閉じ、その実行報告は保存しない"""
    c = _load(tmp_path, [
        _u("質問です", "t1", **HUMAN), _a("答え"),
        _u("<command-message>sl</command-message>\n<command-name>/sl</command-name>", "t2", **HUMAN),
        _u("スキルの本文", "t3", isMeta=True), _a("slを書いた。"),
        _u("次の質問", "t4", **HUMAN), _a("次の答え"),
    ])
    assert [(x["user"], x["assistant"]) for x in c] == [("質問です", "答え"), ("次の質問", "次の答え")]


def test_command_args_are_kept(tmp_path):
    """コマンドの引数は人の言葉なので残す"""
    c = _load(tmp_path, [
        _u("<command-message>recall</command-message>\n<command-name>/recall</command-name>\n"
           "<command-args>あああ いいい</command-args>", "t1", **HUMAN),
        _u("スキルの本文", "t2", isMeta=True), _a("見つけた。"),
    ])
    assert c[0]["user"] == "/recall あああ いいい"
    assert c[0]["assistant"] == "見つけた。"


def _chunk(assistant):
    return {"session_id": "s", "project": "C:/p", "user": "質問です", "assistant": assistant, "timestamp": "t1"}


def test_extended_reply_updates_saved_row(tmp_path):
    """保存済みの返答が伸びたら置き換わり、ベクトルは作り直しになり、検索の索引も追いつく"""
    db = tmp_path / "m.db"
    init_db(db)
    save_chunks_text_only([_chunk("調べている。")], db)
    conn = _get_conn(db)
    conn.execute("UPDATE memories SET embedding = x'00000000'")
    conn.commit()
    assert save_chunks_text_only([_chunk("調べている。\n\n独自合図語の結果。")], db) == 0
    rows = conn.execute("SELECT assistant_text, embedding FROM memories").fetchall()
    assert len(rows) == 1
    assert rows[0][0].endswith("独自合図語の結果。") and rows[0][1] is None
    assert conn.execute("SELECT count(*) FROM memories_fts WHERE memories_fts MATCH '\"独自合図語\"'").fetchone()[0] == 1
    conn.close()


def test_shrunk_or_rewritten_reply_is_not_touched(tmp_path):
    """短くなった・書き換わった返答では、保存済みの行を触らない"""
    db = tmp_path / "m.db"
    init_db(db)
    save_chunks_text_only([_chunk("長い元の返答です。")], db)
    save_chunks_text_only([_chunk("長い")], db)
    save_chunks_text_only([_chunk("まったく別の、もっと長い返答に書き換わった。")], db)
    conn = _get_conn(db)
    assert conn.execute("SELECT assistant_text FROM memories").fetchone()[0] == "長い元の返答です。"
    conn.close()


# 検査用の鍵は、そのまま書くと鍵の検査に引っかかるので、実行時に組み立てる
_B = "A1b2C3d4E5f6G7h8I9j0"


@pytest.mark.parametrize("secret", [
    "sk-" + "ant-api03-" + _B * 2,
    "sk" + "_live_" + _B,
    "wh" + "sec_" + _B,
    "gh" + "p_" + _B * 2,
    "AK" + "IA" + "ABCDEFGHIJ123456",
    "AI" + "za" + (_B * 2)[:35],
    "xo" + "xb-" + _B,
    "ey" + "J" + _B + "." + _B + "." + _B,
    "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----",
])
def test_whole_secret_is_masked(secret):
    out = redact(f"鍵は {secret} だ")
    assert secret not in out and MASK in out and out.startswith("鍵は ") and out.endswith(" だ")


@pytest.mark.parametrize("text,leak", [
    ("postgres" + "://user:hunter22@db.example.com/x", "hunter22"),
    ("CLERK_SECRET" + "_KEY=abcdefgh1234", "abcdefgh1234"),
    ("Authorization: Bearer " + _B + _B, _B),
    ("パスワードは abc12345 だ", "abc12345"),
    ("暗証番号：4821", "4821"),
])
def test_value_after_name_is_masked(text, leak):
    out = redact(text)
    assert leak not in out and MASK in out


@pytest.mark.parametrize("text", [
    "トークンを使いすぎだ。max_tokens=4096 で呼ぶ。",
    "パスワードは変更した。パスワードを忘れた。",
    "https://github.com/sakuranjunkie-staff/sui-memory",
    "sk-learn と skills を使う",
    "",
])
def test_ordinary_text_is_unchanged(text):
    assert redact(text) == text


# ---- Fable の指摘（2026-11-30）から足した試験 ----

LOCAL = ("<command-name>/{0}</command-name>\n            <command-message>{0}</command-message>\n"
         "            <command-args></command-args>")


@pytest.mark.parametrize("name", ["exit", "model", "login", "compact"])
def test_local_command_keeps_pair_open(tmp_path, name):
    """Claude Code 自身のコマンドの後に来た返答は、元の質問の続きとして残る"""
    c = _load(tmp_path, [
        _u("調べてくれ", "t1", **HUMAN), _a("裏で調べる。"),
        _u(LOCAL.format(name), "t2"),
        _u("<local-command-stdout>Bye!</local-command-stdout>", "t3"),
        _u("<task-notification>done</task-notification>", "t4", origin={"kind": "task-notification"}),
        _a("結果はこうだ。"),
    ])
    assert [(x["user"], x["assistant"]) for x in c] == [("調べてくれ", "裏で調べる。\n\n結果はこうだ。")]


@pytest.mark.parametrize("text", [
    "<command-name>/sl</command-name> ←これが記録に出るのは何だ？",
    "<command-message>sl</command-message>\n<command-name>/sl</command-name>\nこの行の意味を教えてくれ",
    "<command-name>/recall</command-name><command-args>あああ</command-args>\nこの行は何だ？",
    "/sl。対象=の指示文はどこで作っている？",
    "/sl。対象=C:/Users/x/a.jsonl。この文は何だ？",
])
def test_human_quoting_command_is_kept(tmp_path, text):
    """人の印がある文は、コマンドの行や自動/slの指示文で始まっていても、打った全文が残る"""
    c = _load(tmp_path, [_u(text, "t1", **HUMAN), _a("それはこうだ。")])
    assert [x["user"] for x in c] == [text]


def test_auto_sl_prompt_is_dropped(tmp_path):
    """自動/slの指示文（人の印が無い）とその返答は保存しない"""
    assert _load(tmp_path, [_u("/sl。対象=C:/Users/x/a.jsonl。自動/slなので", "t1"), _a("書いた。")]) == []


def test_old_skill_row_without_origin_is_command(tmp_path):
    """印の無い古い記録でも、スキルのコマンドの実行報告は保存しない"""
    assert _load(tmp_path, [
        _u("<command-message>sl is running…</command-message>\n<command-name>/sl</command-name>", "t1"),
        _a("slを書いた。"),
    ]) == []


def _queued(text, ts, kind="human", **kw):
    """作業中に打たれた発言の行（本物の形）"""
    return {"type": "attachment", "timestamp": ts, "sessionId": "s1", "cwd": "C:/p",
            "attachment": {"type": "queued_command", "commandMode": "prompt",
                           "origin": {"kind": kind}, "prompt": text, **kw}}


def test_midturn_utterance_is_saved(tmp_path):
    """作業中に打たれた発言が、自分の組として残り、その後の返答がそちらに付く"""
    c = _load(tmp_path, [
        _u("最初の質問", "t1", **HUMAN), _a("答えている途中。"),
        _queued("待て、そこは違う。こうしてくれ", "t2"), _a("直した。"),
    ])
    assert [(x["user"], x["assistant"], x["timestamp"]) for x in c] == [
        ("最初の質問", "答えている途中。", "t1"),
        ("待て、そこは違う。こうしてくれ", "直した。", "t2"),
    ]
    assert c[1]["session_id"] == "s1" and c[1]["project"] == "C:/p"


def test_midturn_before_any_reply_is_joined(tmp_path):
    """返答がまだ付いていない時に打たれた発言は、前の発言につながり、どちらも落ちない"""
    c = _load(tmp_path, [
        _u("最初の質問", "t1", uuid="1", parentUuid="0", **HUMAN),
        {"type": "assistant", "uuid": "2", "parentUuid": "1",
         "message": {"content": [{"type": "tool_use", "id": "x", "name": "Bash", "input": {}}]}},
        {"type": "user", "uuid": "3", "parentUuid": "2",
         "message": {"content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}},
        {**_queued([{"type": "image", "source": {}}, {"type": "text", "text": "この絵も見てくれ"}], "t2"),
         "uuid": "4", "parentUuid": "3"},
        {**_queued("急いでくれ", "t3"), "uuid": "5", "parentUuid": "4"},
        _a("両方見た。"),
    ])
    assert [(x["user"], x["timestamp"]) for x in c] == [("最初の質問\nこの絵も見てくれ\n急いでくれ", "t3")]


def test_interrupted_then_added_is_joined(tmp_path):
    """返答の前に中断して足した発言は、前の発言につながる"""
    c = _load(tmp_path, [
        _u("最初の質問", "t1", uuid="1", parentUuid="0", **HUMAN),
        _u("[Request interrupted by user]", "t2", uuid="2", parentUuid="1"),
        _u("これも頼む", "t3", uuid="3", parentUuid="2", **HUMAN), _a("両方やった。"),
    ])
    assert [x["user"] for x in c] == ["最初の質問\nこれも頼む"]


@pytest.mark.parametrize("first,second", [
    (dict(uuid="1", parentUuid="0"), dict(uuid="2", parentUuid="0")),          # 兄弟＝書き直し
    (dict(uuid="1", parentUuid=None), dict(uuid="2", parentUuid=None)),        # 会話の頭での書き直し
    (dict(uuid="1", parentUuid="0"), dict(uuid="2", parentUuid="2")),          # 輪になった記録
    (dict(), dict()),                                                          # 番号の無い古い記録
    (dict(uuid=1, parentUuid=[]), dict(uuid=2, parentUuid={})),                # 形の違う番号
])
def test_rewritten_utterance_replaces_the_first(tmp_path, first, second):
    """取り消して書き直した発言は、前の発言につながず、書き直した方だけが残る"""
    c = _load(tmp_path, [
        _u("ああああ", "t1", **first, **HUMAN),
        _u("ああああいいいい", "t2", **second, **HUMAN), _a("うううう"),
    ])
    assert [(x["user"], x["timestamp"]) for x in c] == [("ああああいいいい", "t2")]


@pytest.mark.parametrize("entry", [
    _queued("別のClaudeの報告", "t2", kind="peer"),
    _queued("別のClaudeの報告", "t2", isMeta=True),
    _queued("<task-notification>x", "t2", kind="task-notification"),
    {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "bash",
                                          "origin": {"kind": "human"}, "prompt": "ls"}},
    {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "印が無い"}},
    {"type": "attachment", "attachment": None},
    {"type": "attachment"},
])
def test_other_attachments_are_ignored(tmp_path, entry):
    """人の印の無い添付の行は、発言にならず、組も閉じない"""
    c = _load(tmp_path, [_u("質問です", "t1", **HUMAN), _a("前半。"), entry, _a("後半。")])
    assert [(x["user"], x["assistant"]) for x in c] == [("質問です", "前半。\n\n後半。")]


def test_broken_lines_do_not_lose_the_session(tmp_path):
    """壊れた行があっても、その行だけが捨てられて、他の組は残る"""
    p = tmp_path / "t.jsonl"
    good = [_u("質問です", "t1", **HUMAN), _a("答え")]
    p.write_bytes(
        b"\xef\xbb\xbf" + json.dumps(good[0], ensure_ascii=False).encode() + b"\n"
        + b'{"type":"user","message":null}\n[1,2,3]\n"x"\nnull\n{"broken\n\xff\xfe bytes\n'
        + b'{"type":"assistant","message":"str"}\n{"type":"user","message":{"content":null}}\n'
        + json.dumps(good[1], ensure_ascii=False).encode() + b"\n"
    )
    assert [(x["user"], x["assistant"]) for x in load_chunks(str(p))] == [("質問です", "答え")]


def _rows(db):
    conn = _get_conn(db)
    try:
        return [tuple(r) for r in conn.execute("SELECT user_text, assistant_text FROM memories ORDER BY id")]
    finally:
        conn.close()


KEY = "sk-" + "ant-api03-" + _B * 2


def test_unmasked_old_row_is_extended_and_masked(tmp_path):
    """伏せ字を入れる前に保存された行でも、返答が伸びれば追いつき、鍵も伏せられる"""
    db = tmp_path / "m.db"
    init_db(db)
    old = {**_chunk("鍵は" + KEY + "だな。"), "user": "鍵は" + KEY + "だ"}
    save_chunks_text_only([old], db)
    new = {**old, "user": redact(old["user"]), "assistant": redact(old["assistant"] + "\n\n続き。")}
    counts = {}
    assert save_chunks_text_only([new], db, counts) == 0
    assert counts["extended"] == 1
    assert _rows(db) == [(new["user"], new["assistant"])]
    assert KEY not in str(_rows(db))


def test_same_content_is_not_rewritten(tmp_path):
    """変わっていない組は書き換えない（ベクトルを無駄に作り直さない）"""
    db = tmp_path / "m.db"
    init_db(db)
    save_chunks_text_only([_chunk("返答。")], db)
    counts = {}
    save_chunks_text_only([_chunk("返答。")], db, counts)
    assert counts["extended"] == 0


def test_forked_session_is_not_saved_twice(tmp_path):
    """写しの会話（別の会話IDで、時刻と発言が同じ）は入らない。時刻が違えば入る"""
    db = tmp_path / "m.db"
    init_db(db)
    base = {**_chunk("返答。"), "timestamp": "2026-11-22T20:35:22.717Z"}
    save_chunks_text_only([base], db)
    assert save_chunks_text_only([{**base, "session_id": "fork"}], db) == 0
    assert save_chunks_text_only([{**base, "session_id": "fork", "timestamp": "2026-11-22T20:35:22.718Z"}], db) == 1


def test_same_second_from_two_people_are_both_saved(tmp_path):
    """秒までの時刻を渡す呼び出し元で、別の人の同じ挨拶が落ちない"""
    db = tmp_path / "m.db"
    init_db(db)
    base = {**_chunk("おはよう。"), "user": "おはよう", "timestamp": "2026-11-30T07:00:00"}
    assert save_chunks_text_only([{**base, "session_id": "alice_1"}], db) == 1
    assert save_chunks_text_only([{**base, "session_id": "bob_1"}], db) == 1


def test_concurrent_saves_do_not_duplicate(tmp_path):
    """同時に保存しても、同じ組が二重に入らない"""
    import threading
    db = tmp_path / "m.db"
    init_db(db)
    chunks = [{**_chunk("返答。"), "timestamp": f"t{i}"} for i in range(50)]
    ths = [threading.Thread(target=save_chunks_text_only, args=(chunks, db)) for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert len(_rows(db)) == 50


def test_reply_grown_during_embedding_gets_no_stale_vector(tmp_path, monkeypatch):
    """ベクトル化の最中に返答が伸びたら、古い文のベクトルを付けない。次の回で付く"""
    import types
    from storage import embed_pending
    db = tmp_path / "m.db"
    init_db(db)
    save_chunks_text_only([_chunk("調べている。")], db)
    fake = types.ModuleType("embedder")

    def embed(texts):
        # ベクトル化している間に、返答が伸びた
        save_chunks_text_only([_chunk("調べている。\n\n結果。")], db)
        return [[float(len(t)), 0.0] for t in texts]

    fake.embed = embed
    monkeypatch.setitem(sys.modules, "embedder", fake)
    assert embed_pending(db_path=db) == 0
    conn = _get_conn(db)
    assert conn.execute("SELECT embedding FROM memories").fetchone()[0] is None
    conn.close()
    assert embed_pending(db_path=db) == 1


# ---- 伏せ字：日本語に続く鍵・遅さ・誤爆 ----

@pytest.mark.parametrize("before", ["鍵は", "（", "「", "key_", "、", "=", "\n", ""])
@pytest.mark.parametrize("secret", [
    KEY,
    "sk-" + "proj-" + _B * 2,
    "sk-" + _B * 2,
    "sk" + "_live_" + _B,
    "wh" + "sec_" + _B,
    "gh" + "p_" + _B * 2,
    "github" + "_pat_" + _B * 2,
    "AK" + "IA" + "ABCDEFGHIJ123456",
    "AI" + "za" + (_B * 2)[:35],
    "xo" + "xb-" + _B,
    "hf" + "_" + _B * 2,
    "npm" + "_" + _B * 2,
    "xai" + "-" + _B * 2,
    "SG" + "." + _B + "." + _B,
    "ey" + "J" + _B + "." + _B + "." + _B,
])
def test_secret_right_after_japanese_is_masked(before, secret):
    """直前が日本語・括弧・下線でも伏せる。後ろの日本語は残る"""
    out = redact(f"{before}{secret}だ。")
    assert out == f"{before}{MASK}だ。"


_PW = "Zx9" + "qLm42pp"


@pytest.mark.parametrize("text", [
    "接続先はpostgres" + f"://user:{_PW}@db.example.com/x",
    "postgres" + f"://user:p@ss{_PW}@host:5432/db?a=b@c",
    "postgres" + f"://user:pa/{_PW}@host/db",
    "redis" + f"://:{_PW}@host:6379/0",
    "https" + f"://user:{_PW}@example.com/a/b",
    "設定はCLERK_SECRET" + f"_KEY={_PW}",
    "ADMIN_PASSWORD" + f'="my pass {_PW}"',
    "$env:XAI_API" + f"_KEY = '{_PW}'",
    "DB_PASSWORD" + f"=${_PW}",
    "ヘッダはBearer " + _PW * 3,
    "パスワードは" + _PW,
    "-----BEGIN RSA " + f"PRIVATE KEY-----\\nMIIabc{_PW * 3}\\n-----END RSA " + "PRIVATE KEY-----",
    "-----BEGIN " + f"PRIVATE KEY-----\nMIIabc{_PW * 3}\n(以下略)",
    "> -----BEGIN " + f"PRIVATE KEY-----\n> MIIabc{_PW * 3}\n> ab==\n> -----END " + "PRIVATE KEY-----",
])
def test_value_forms_are_masked(text):
    out = redact(text)
    assert _PW not in out and MASK in out
    assert redact(out) == out


@pytest.mark.parametrize("text,leak", [
    # 数字を含まない鍵・数だけの鍵
    ("GITHUB_TOKEN" + "=AbCdEfGhIjKlMnOp", "AbCdEfGhIjKlMnOp"),
    ("XAI_API" + "_KEY=abcdefghijklmnop", "abcdefghijklmnop"),
    ("BOT_TOKEN" + "=1234567890123", "1234567890123"),
    ("MAX_API" + "_KEY=AbCdEfGhIjKl", "AbCdEfGhIjKl"),
    # 途中に - や _ が挟まる鍵、数字の無い長い鍵
    ("sk-" + "Ab3dEf-Gh7jKl_Mn2pQr-St9vWx", "Gh7jKl"),
    ("sk-" + "AbCdEfGhIjKlMnOpQrStUvWx", "AbCdEfGh"),
])
def test_unusual_keys_are_masked(text, leak):
    assert leak not in redact(text)


_PREFIXES = ["", "ADMIN_", "ACCOUNT_", "DISCOUNT_", "MAXIMUS_", "SIZER_", "NUMBER_", "MINIO_", "MY_", "MAX_", "X2_"]
_KEY_NAMES = ["PASSWORD", "PASSWD", "SECRET", "API_KEY", "APIKEY", "TOKEN"]
_VALUES = ["hunterhunter", "correct-horse-battery", "123456789012", "Passw0rd!x", "ABCDEFGHIJ", "p@ss/w0rd", "a" * 40,
           # 印や参照の形で始まるだけの、本物の値
           "${x}realvalue9", "$ecretvalue1", "<real9value", "[real9value", "%real9value", "{{real9value",
           "abc(def1234", "env.Passw0rd!x", "os.environ9!x", "self.!Passw0rd", "=real9value", "***real9value", "$(real9value"]


@pytest.mark.parametrize("value", _VALUES)
@pytest.mark.parametrize("word", _KEY_NAMES)
@pytest.mark.parametrize("prefix", _PREFIXES)
@pytest.mark.parametrize("wrap", ["{}", '"{}"', "'{}'"])
def test_every_name_and_value_is_masked(prefix, word, value, wrap):
    """名前と値の総当たり。設定とみなすのは MAX_TOKEN= の数か小文字の単語だけ"""
    if prefix == "MAX_" and word == "TOKEN" and value in ("hunterhunter", "correct-horse-battery", "123456789012"):
        pytest.skip("設定とみなす組み合わせ")
    out = redact(f"設定は{prefix}{word}={wrap.format(value)} だ。")
    assert value not in out and MASK in out and out.endswith(" だ。")


@pytest.mark.parametrize("value", [v for v in _VALUES if any(c.isdigit() for c in v)])
def test_japanese_password_values_are_masked(value):
    assert value not in redact(f"パスワードは{value} だ。")


@pytest.mark.parametrize("value", [v for v in _VALUES if not set(v) & set("/[]<>{}")])
def test_url_password_values_are_masked(value):
    out = redact("接続先は" + f"postgres://user:{value}@db.example.com:5432/x だ。")
    assert value not in out and out.endswith("@db.example.com:5432/x だ。")


@pytest.mark.parametrize("limit", [0, -1, 201, 10**9])
def test_daemon_rejects_out_of_range_limits(limit):
    """検索とベクトル化の件数は、範囲の外なら受け付けない"""
    import daemon
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        daemon.SearchRecentRequest(query="x", limit=limit)
    if limit <= 0 or limit > 1000:
        with pytest.raises(ValidationError):
            daemon.EmbedPendingRequest(batch_size=limit)


def test_candidates_are_capped(tmp_path, monkeypatch):
    """関数を直に呼んでも、候補の数には上限がある"""
    import retriever
    seen = []
    monkeypatch.setattr(retriever, "fts_search", lambda q, limit, **k: seen.append(limit) or [])
    for limit in (1, 40, 10**9):
        retriever.search_recent("x", limit=limit, use_vector=False, db_path=tmp_path / "m.db")
    assert seen == [20, 40, retriever.MAX_CANDIDATES]


@pytest.mark.parametrize("text", [
    "http://127.0.0.1:7766に投げる。連絡はfoo@example.comへ",
    "http://localhost:3000/path/foo@example.com",
    "http://localhost:3000を開いて@app.postの定義を見る",
    "redis://localhost:6379/0?x=a@b",
    "ssh://git@github.com:22/a/b.git",
    "postgresql://postgres:<password>@host/db と postgresql://u:[YOUR-PASSWORD]@h",
    "ANTHROPIC_API_KEY=process.env.ANTHROPIC_API_KEY",
    'API_KEY = os.environ.get("ANTHROPIC_API_KEY2")',
    "CLERK_SECRET_KEY=<ここに鍵を入れる>",
    "DB_PASSWORD=${DB_PASSWORD2}",
    "MAX_TOKENS=1000000 と TOKEN_BUDGET=unlimited_mode",
    "if SUI_TOKEN == expected_value_here2:",
    "パスワード: bcrypt(10ラウンド)でハッシュ化",
    "パスワードは2026-11-30に変えた",
    "-----BEGIN PRIVATE KEY----- という行で始まり、-----END PRIVATE KEY----- で終わる。",
    "-----BEGIN PRIVATE KEY----- is the first line and the rest is the body",
    "sk-learn-pipeline-with-very-long-name-here を使う",
    "risk-management-framework-2026-edition",
])
def test_lookalikes_are_unchanged(text):
    assert redact(text) == text


@pytest.mark.parametrize("unit,n", [
    ("ab-", 130000), ("a.", 200000), ("www.example.co.jp-", 20000), ("x://y:", 60000),
    ("-----BEGIN " + "PRIVATE KEY-----\nabc\n", 12000), ("sk-", 130000), ("eyJ_", 60000), ("eyJ-", 60000),
    ("SECRET", 60000), ("A_SECRET=", 40000), ('A_SECRET="', 40000), ("SG.", 130000), ("Bearer ", 60000),
    ("パスワードは", 60000), ("://a:b@", 60000), ("Aa1+/", 80000), ("A", 400000), (" ", 400000),
    ("-----BEGIN " + "PRIVATE KEY-----" + "\n" * 8, 12000), ("\\n", 200000),
])
def test_long_text_stays_fast(unit, n):
    """長い文字列でも、時間が二乗に伸びない（約40万字で2秒以内）"""
    import time
    t = time.perf_counter()
    redact(unit * n)
    assert time.perf_counter() - t < 2.0
