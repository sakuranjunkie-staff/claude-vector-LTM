"""
test_second_review.py - 二度目の見直しで「壊しても試験が落ちない」と分かった所と、見つかった穴のテスト（2026-11-30）
"""

import io
import json
import sys
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest

import storage
from chunker import load_chunks
from redact import MASK, redact
from storage import _get_conn, init_db, save_chunks_text_only

HUMAN = {"origin": {"kind": "human"}}
B = "A1b2C3d4E5f6G7h8I9j0"
KEY = "sk-" + "ant-api03-" + B * 2


def _u(text, ts, **kw):
    return {"type": "user", "message": {"content": text}, "timestamp": ts, "sessionId": "s1", "cwd": "C:/p", **kw}


def _a(text, ts="", **kw):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, "timestamp": ts, **kw}


def _q(text, ts, **kw):
    return {"type": "attachment", "timestamp": ts, "sessionId": "s1", "cwd": "C:/p",
            "attachment": {"type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"}, "prompt": text}, **kw}


def _load(tmp_path, entries):
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in entries), encoding="utf-8")
    return load_chunks(str(p))


# ---- 切り分け ----

def test_both_sides_are_masked(tmp_path):
    """発言も返答も、組になる時に伏せられる"""
    c = _load(tmp_path, [_u("鍵は" + KEY + "だ", "t1", **HUMAN), _a("受け取った。" + KEY)])
    assert c[0]["user"] == f"鍵は{MASK}だ" and c[0]["assistant"] == f"受け取った。{MASK}"


@pytest.mark.parametrize("kind", ["peer", "task-notification", "何か新しい種類"])
def test_rows_not_from_a_person_are_dropped_by_the_mark(tmp_path, kind):
    """書き出しが普通の文でも、人でない印があれば発言にしない"""
    c = _load(tmp_path, [_u("質問です", "t1", **HUMAN), _a("前半。"), _u("普通の文に見える報告", "t2", origin={"kind": kind}), _a("後半。")])
    assert [(x["user"], x["assistant"]) for x in c] == [("質問です", "前半。\n\n後半。")]


def test_sidechain_is_not_our_conversation(tmp_path):
    c = _load(tmp_path, [_u("質問です", "t1", **HUMAN), _a("前半。"), _u("サブへの指示文", "t2", isSidechain=True), _a("サブの返答", isSidechain=True), _a("後半。")])
    assert [(x["user"], x["assistant"]) for x in c] == [("質問です", "前半。\n\n後半。")]


@pytest.mark.parametrize("rows", [2, 50, 3000])
def test_follow_up_after_many_tool_rows_is_joined(tmp_path, rows):
    """間に道具の行がいくつあっても、続きの発言なら前の発言を落とさない"""
    es = [_u("最初の依頼です", "t1", uuid="u0", parentUuid=None, **HUMAN)]
    es += [{"type": "assistant", "uuid": f"u{i}", "parentUuid": f"u{i - 1}", "message": {"content": [{"type": "tool_use"}]}} for i in range(1, rows)]
    es += [_u("後から足した依頼", "t2", uuid="last", parentUuid=f"u{rows - 1}", **HUMAN), _a("両方やった。")]
    assert [x["user"] for x in _load(tmp_path, es)] == ["最初の依頼です\n後から足した依頼"]


def test_rewrite_in_a_long_session_is_not_joined(tmp_path):
    """長い会話の終わりで書き直しても、会話の頭まで遡って「続き」と見誤らない"""
    es = []
    for i in range(0, 3000, 2):
        es += [_u(f"質問その{i}", f"a{i}", uuid=f"u{i}", parentUuid=f"u{i - 1}", **HUMAN), _a("答え", uuid=f"u{i + 1}", parentUuid=f"u{i}")]
    es += [_u("取り消した発言", "x1", uuid="x1", parentUuid="u2999", **HUMAN), _u("書き直した発言", "x2", uuid="x2", parentUuid="u2999", **HUMAN), _a("答え")]
    t = time.perf_counter()
    assert _load(tmp_path, es)[-1]["user"] == "書き直した発言"
    assert time.perf_counter() - t < 2


@pytest.mark.parametrize("n", [1, 2, 3])
def test_same_text_recorded_twice_is_not_doubled(tmp_path, n):
    """作業中の発言と同じ文が user の行でも記録された時に、二重にならない"""
    es = [_u("最初の依頼です", "t0", uuid="0", parentUuid=None, **HUMAN), _a("了解", uuid="r", parentUuid="0"),
          _q("同じ文の発言です", "t1", uuid="1", parentUuid="r")]
    es += [_u("同じ文の発言です", f"t{i + 1}", uuid=str(i + 1), parentUuid=str(i), **HUMAN) for i in range(1, n + 1)]
    assert [x["user"] for x in _load(tmp_path, es + [_a("答え")])] == ["最初の依頼です", "同じ文の発言です"]


def test_joined_then_same_text_is_not_doubled(tmp_path):
    es = [_u("最初の依頼です", "t0", uuid="0", parentUuid=None, **HUMAN), _q("足した発言", "t1", uuid="1", parentUuid="0"),
          _u("足した発言", "t2", uuid="2", parentUuid="1", **HUMAN), _a("答え")]
    assert [x["user"] for x in _load(tmp_path, es)] == ["最初の依頼です\n足した発言"]


@pytest.mark.parametrize("bad", [
    '{"type":"assistant","message":{"content":[{"type":"text","text":null}]}}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":5}]}}',
    '{"type":"assistant","message":{"content":{"a":1}}}',
    '{"type":"user","message":{"content":[null,5,"x"]}}',
    '{"type":"x","n":' + "9" * 5000 + "}",
    '{"type":"attachment","attachment":{"type":"queued_command","commandMode":"prompt","origin":{"kind":"human"},"prompt":{"a":1}}}',
    '{"uuid":["x"],"parentUuid":{"a":1},"type":"user"}',
])
def test_broken_value_does_not_lose_the_session(tmp_path, bad):
    """値の壊れた行があっても、その行だけが効かず、会話は残る"""
    c = _load(tmp_path, [_u("質問です", "t1", **HUMAN), bad, _a("答え")])
    assert [(x["user"], x["assistant"]) for x in c] == [("質問です", "答え")]


@pytest.mark.parametrize("key,value", [("timestamp", None), ("timestamp", 5), ("sessionId", None), ("sessionId", {"a": 1}), ("cwd", None), ("cwd", [])])
def test_broken_key_is_saved_as_empty(tmp_path, key, value):
    db = tmp_path / "m.db"
    init_db(db)
    c = _load(tmp_path, [{**_u("質問です", "t1", **HUMAN), key: value}, _a("答え")])
    assert save_chunks_text_only(c, db) == 1


def test_lone_surrogate_is_saved(tmp_path):
    db = tmp_path / "m.db"
    init_db(db)
    c = _load(tmp_path, ['{"type":"user","message":{"content":"質問\\ud83dです"},"timestamp":"t1","sessionId":"s1"}', _a("答え"), _u("次の質問", "t2", **HUMAN), _a("次")])
    assert save_chunks_text_only(c, db) == 2


def test_time_of_the_last_reply(tmp_path):
    """通知の後に足された返答の時刻が分かる（増分の session_log が、その組を拾うため）"""
    c = _load(tmp_path, [_u("調べてくれ", "t1", **HUMAN), _a("調べる。", "t2"), _u("<task-notification>x", "t3", origin={"kind": "task-notification"}),
                         _a("結果。", "t9"), _u("次の質問", "u1", **HUMAN), _a("答え", "u2")])
    assert [x["last_reply"] for x in c] == ["t9", "u2"]


# ---- 保存 ----

TS = "2026-11-22T20:35:22.717Z"


def _c(user="質問です", assistant="返答。", ts=TS, session="s1"):
    return {"session_id": session, "project": "C:/p", "user": user, "assistant": assistant, "timestamp": ts}


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "m.db"
    init_db(p)
    return p


def _rows(db):
    conn = _get_conn(db)
    try:
        return [tuple(r) for r in conn.execute("SELECT user_text, assistant_text FROM memories ORDER BY id")]
    finally:
        conn.close()


def test_check_and_insert_are_one_transaction(db, monkeypatch):
    """確認と書き込みの間に、別の保存が割り込めない"""
    real = storage._build_to_insert

    def slow(cur, chunks):
        r = real(cur, chunks)
        time.sleep(0.2)
        return r

    monkeypatch.setattr(storage, "_build_to_insert", slow)
    ths = [threading.Thread(target=save_chunks_text_only, args=([_c()], db)) for _ in range(3)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert len(_rows(db)) == 1


def test_prompt_grown_at_the_head_is_the_same_pair(db):
    """前の発言がつながって頭に伸びた組は、同じ組として置き換わる"""
    save_chunks_text_only([_c("後の発言")], db)
    counts = {}
    assert save_chunks_text_only([_c("前の発言\n後の発言")], db, counts) == 0
    assert counts["extended"] == 1 and _rows(db) == [("前の発言\n後の発言", "返答。")]


def test_different_prompt_is_never_replaced(db):
    """時刻が同じでも、発言が違えば置き換えない"""
    save_chunks_text_only([_c("ある質問")], db)
    save_chunks_text_only([_c("別の質問", "返答。もっと長い返答。")], db)
    assert _rows(db) == [("ある質問", "返答。")]
    save_chunks_text_only([_c("ある質問です", "返答。もっと長い返答。")], db)
    assert _rows(db) == [("ある質問", "返答。")]


def test_copy_of_a_pair_grown_at_the_head_is_not_saved(db):
    """頭に伸びた組の写し（伸びる前の形）は入らない"""
    save_chunks_text_only([_c("前の発言\n後の発言")], db)
    assert save_chunks_text_only([_c("後の発言", session="fork")], db) == 0


def test_index_for_the_copy_check_exists(db):
    conn = _get_conn(db)
    plan = " ".join(str(tuple(r)) for r in conn.execute("EXPLAIN QUERY PLAN SELECT user_text FROM memories WHERE timestamp = 'x'"))
    conn.close()
    assert "idx_memories_timestamp" in plan


# ---- フック ----

@pytest.fixture
def hook(monkeypatch, tmp_path, db):
    for name in ("stdout", "stderr"):
        if not hasattr(getattr(sys, name), "reconfigure"):
            monkeypatch.setattr(getattr(sys, name), "reconfigure", lambda **k: None, raising=False)
    import hook as h
    monkeypatch.setattr(h, "init_db", lambda: None)
    monkeypatch.setattr(h, "save_chunks_text_only", lambda chunks, counts=None: save_chunks_text_only(chunks, db, counts))
    monkeypatch.delenv("KIZAMI_AUTO_SL_FORK", raising=False)
    t = tmp_path / "t.jsonl"

    def run(entries):
        t.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(json.dumps({"transcript_path": str(t)}).encode())))
        h.main()

    return run


def test_hook_saves_and_reports_the_counts(hook, db, capsys):
    """保存した件数と、伸びた返答を置き換えた件数を知らせる"""
    q = _u("質問です", TS, **HUMAN)
    hook([q, _a("前半。")])
    assert "1件のメモリを保存、0件の返答を更新" in capsys.readouterr().err
    hook([q, _a("前半。"), _a("後半。")])
    assert "0件のメモリを保存、1件の返答を更新" in capsys.readouterr().err
    assert _rows(db) == [("質問です", "前半。\n\n後半。")]


def test_hook_does_nothing_in_an_auto_sl_copy(hook, db, monkeypatch):
    """自動/slの写しの中では保存しない"""
    monkeypatch.setenv("KIZAMI_AUTO_SL_FORK", "1")
    hook([_u("質問です", TS, **HUMAN), _a("返答。")])
    assert _rows(db) == []


# ---- daemon ----

def test_latest_transcript_skips_copies_and_subagents(tmp_path, monkeypatch):
    """パスの指定が無い時、自動/slの写しとサブエージェントの記録を飛ばして、一番新しい会話を選ぶ"""
    import os
    import daemon
    monkeypatch.setattr(daemon.Path, "home", classmethod(lambda cls: tmp_path))
    d = tmp_path / ".claude" / "projects" / "p"
    (d / "x" / "subagents").mkdir(parents=True)
    (d / "main.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
    (d / "fork.jsonl").write_text('{"type":"x"}\n{"type":"queue-operation","content":"/sl。対象=C:/x"}\n', encoding="utf-8")
    (d / "late.jsonl").write_text('{"type":"x"}\n' * 60 + '{"type":"queue-operation","content":"/sl。対象=C:/x"}\n', encoding="utf-8")
    (d / "x" / "subagents" / "s.jsonl").write_text("{}\n", encoding="utf-8")
    now = time.time()
    for i, n in enumerate(("late.jsonl", "main.jsonl", "fork.jsonl", "x/subagents/s.jsonl")):
        os.utime(d / n, (now + i, now + i))
    assert daemon._find_latest_transcript().name == "main.jsonl"
    os.utime(d / "late.jsonl", (now + 9, now + 9))
    assert daemon._find_latest_transcript().name == "late.jsonl"     # 深い行にあるのは、写しではなく元の会話


def test_daemon_embeds_one_request_at_a_time(monkeypatch):
    """ベクトル化の要求が重なっても、一度に一つだけ走る"""
    import daemon
    now, worst = [0], [0]

    def slow(**k):
        now[0] += 1
        worst[0] = max(worst[0], now[0])
        time.sleep(0.05)
        now[0] -= 1
        return 1

    monkeypatch.setattr(storage, "embed_pending", slow)
    monkeypatch.setattr(storage, "embed_pieces", lambda **k: 0)
    ths = [threading.Thread(target=daemon._embed_pending, kwargs={"batch_size": 1}) for _ in range(5)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert worst[0] == 1


@pytest.mark.parametrize("size", [0, -1, 1001])
def test_save_and_embed_rejects_out_of_range_batch(size):
    import daemon
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        daemon.SaveAndEmbedRequest(batch_size=size)


# ---- 伏せ字 ----

BODY = [B * 3 + "Zz01", B * 3 + "+/Ab", B * 3 + "Cd23", "Ef45" + B, B * 3 + "Gh67", "Yz=="]


@pytest.mark.parametrize("end", [True, False])
@pytest.mark.parametrize("fmt", ["{}", "    {}", "        {}", "\t\t\t{}", "{n:6d}\t{}", "{n}→{}", "{n}: {}", "| {}", "# {}", "// {}", "- {}", "* {}", "> {}", "> > {}", '"{}",', "'{}' +", "{}<br>"])
def test_private_key_with_decorated_lines(fmt, end):
    """行頭や行末に飾りのある秘密鍵も、END の有無に関わらず、本体の行が残らない"""
    lines = ["-----BEGIN RSA " + "PRIVATE KEY-----"] + BODY[:3] + BODY[4:5] + (["-----END RSA " + "PRIVATE KEY-----"] if end else [])
    out = redact("\n".join(fmt.format(x, n=i + 1) for i, x in enumerate(lines)) + "\n終わり。")
    assert MASK in out and out.endswith("終わり。")
    assert not any(x[:40] in out for x in BODY[:3] + BODY[4:5])


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\\n", "\\r\\n", "\\\\n", "<br>", "\n\n\n", " "])
def test_private_key_with_odd_line_breaks_and_short_lines(sep):
    out = redact("鍵：" + sep.join(["-----BEGIN " + "PRIVATE KEY-----"] + BODY + ["-----END " + "PRIVATE KEY-----"]) + "。終わり")
    assert out == f"鍵：{MASK}。終わり"


def test_two_private_keys_and_the_text_between():
    k = "-----BEGIN " + "PRIVATE KEY-----\n" + B * 3 + "\n-----END " + "PRIVATE KEY-----"
    assert redact(f"一つ目{k}間の文{k}終わり") == f"一つ目{MASK}間の文{MASK}終わり"
    cut = "-----BEGIN " + "PRIVATE KEY-----\n" + B * 3 + "\n"
    assert redact(f"{cut}途中で切れた。{k}終わり") == f"{MASK}\n途中で切れた。{MASK}終わり"


@pytest.mark.parametrize("esc", ["\\n", "\\r", "\\t", "\\r\\n"])
@pytest.mark.parametrize("secret", [KEY, "gh" + "p_" + B * 2, "AK" + "IA" + "ABCDEFGHIJ123456", "ey" + "J" + B + "." + B + "." + B, "API" + "_KEY=" + B])
def test_secret_after_an_escaped_line_break(esc, secret):
    """JSON の文字列の中の改行（バックスラッシュと n）の直後でも伏せる"""
    out = redact('{"a": "前の行' + esc + secret + '"}')
    assert B not in out and MASK in out


@pytest.mark.parametrize("text,leak", [
    ("session-" + "ey" + "J" + B + "." + B + "." + B, B),
    ("ey" + "J" + B * 60 + "." + B + "." + B, B),
    ("sk-" + "abc12-def34-ghi56-jkl78-mno90-pqr", "def34"),
    ("API" + '_KEY          = "' + B + '"', B),
    ("A" * 90 + "_SECRET=" + B, B),
    ("DB_" + "PASSWORD=Summer(2024)", "Summer"),
    ("DB_" + "PASSWORD=Summer[2024", "Summer"),
    ("DB_" + "SECRET=$ABC2024", "ABC2024"),
    ("Bearer" + " " * 20 + B, B),
    ("パスワードは" + "a1" * 400, "a1a1"),
    ("postgres" + "://u:pa'ss" + B + "@h/db", B),
    ("postgres" + '://u:pa"ss' + B + "@h/db", B),
])
def test_forms_the_old_version_masked(text, leak):
    """書き直す前の版が伏せていた形を、伏せなくなっていない"""
    assert leak not in redact(text)


@pytest.mark.parametrize("text", [
    "file://C:/Users/x/node_modules/@types/node/index.d.ts",
    "file://d:\\x\\@types",
    "docker://nginx:1.25@sha256:abcdef",
    "http://localhost:3000abc/@vite/client",
    "https://example.com:x/path/a@b",
    '{"url": "redis://h:abc", "mail": "a@b.c"}',
    "API_KEY=$API_KEY",
    "API_KEY=load(x)",
    "パスワード: bcrypt(10) でハッシュ化",
    "-----BEGIN PRIVATE KEY----- で始まり、-----END PRIVATE KEY----- で終わる。",
])
def test_more_lookalikes_are_unchanged(text):
    assert redact(text) == text


@pytest.mark.parametrize("unit,n", [
    ("-----BEGIN " + "PRIVATE KEY-----", 14000), ("-----BEGIN " + "PRIVATE KEY----- x -----END " + "PRIVATE KEY-----", 7000),
    ("-----BEGIN " + "PRIVATE KEY-----\n" + "    1\t" * 8, 6000), ("eyJ-", 100000), ("eyJ_a", 80000), ("://:@/", 70000), ("x://u:'", 60000), ("x://u:\"a", 50000),
    ("API_KEY" + " " * 20, 15000), ("\\nsk-", 80000), ("_SECRET", 60000),
])
def test_long_text_stays_fast_2(unit, n):
    t = time.perf_counter()
    redact(unit * n)
    assert time.perf_counter() - t < 2.5
