"""
test_split_vectors.py - 長い返答の続きのベクトルのテスト（2026-11-30）

モデルは使わない。文に含まれる合図語の有無だけで向きが決まる、作り物のベクトルを使う。
"""

import sqlite3
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest

import storage
from storage import _get_conn, _split_reply, embed_pending, embed_pieces, init_db, save_chunks_text_only, vector_search

WORDS = ["りんご", "みかん", "ぶどう"]


def _vec(text):
    """合図語を含むほどその向きに近づくベクトル。embedder と同じく先頭2,000字だけを読む"""
    v = [float(text[:2000].count(w)) for w in WORDS] + [0.01]
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v]


@pytest.fixture(autouse=True)
def fake_embedder(monkeypatch):
    m = types.ModuleType("embedder")
    m.calls = []
    m.embed = lambda texts: (m.calls.append(list(texts)), [_vec(t) for t in texts])[1]
    monkeypatch.setitem(sys.modules, "embedder", m)
    return m


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "m.db"
    init_db(p)
    return p


def _save(db, user, assistant, ts="t1", session="s"):
    save_chunks_text_only([{"session_id": session, "project": "C:/p", "user": user, "assistant": assistant, "timestamp": ts}], db)
    embed_pending(db_path=db)


def _rows(db):
    conn = _get_conn(db)
    try:
        return [tuple(r) for r in conn.execute("SELECT memory_id, piece, embedding IS NULL FROM memory_vectors ORDER BY 1, 2")]
    finally:
        conn.close()


def _all(db):
    while embed_pieces(db_path=db):
        pass


LONG = "りんごの話。" + "あ" * 3000 + "ぶどうの話。" + "い" * 500


def test_answer_in_the_rear_is_found(db):
    """2,000字より後ろの話が、先頭だけの時は当たらず、続きを作ると一番に当たる"""
    _save(db, "質問です", LONG)
    _save(db, "別の質問", "みかんの話", ts="t2")
    assert vector_search(_vec("ぶどう"), db_path=db)[0]["distance"] > 0.5
    _all(db)
    top = vector_search(_vec("ぶどう"), db_path=db)[0]
    assert top["user_text"] == "質問です" and top["distance"] < 0.1


def test_front_still_hits_and_each_pair_appears_once(db):
    """先頭の話でも当たり、一つの組は一度しか出ず、近い方の距離が付く"""
    _save(db, "質問です", LONG)
    _all(db)
    for word in ("りんご", "ぶどう"):
        r = vector_search(_vec(word), db_path=db)
        assert len(r) == 1 and r[0]["distance"] < 0.1
        assert set(r[0]) == {"id", "session_id", "project", "project_name", "user_text", "assistant_text", "timestamp", "created_at", "distance"}


def test_short_pairs_get_a_mark_once(db, fake_embedder):
    """短い組・区切る物の無い組では何も作らず、調べ直しもしない"""
    _save(db, "質問です", "短い返答")
    _save(db, "質問です", "あ" * 1995, ts="t2")
    n = len(fake_embedder.calls)
    _all(db)
    assert len(fake_embedder.calls) == n and all(p == -1 and null for _, p, null in _rows(db))
    before = _rows(db)
    _all(db)
    assert _rows(db) == before


def test_grown_reply_remakes_the_pieces(db):
    """返答が伸びたら、古い続きは消え、新しい文で作り直される"""
    _save(db, "質問です", LONG)
    _all(db)
    assert _rows(db)
    _save_only = {"session_id": "s", "project": "C:/p", "user": "質問です", "assistant": LONG + "う" * 2500 + "みかんの話。", "timestamp": "t1"}
    save_chunks_text_only([_save_only], db)
    assert _rows(db) == []
    embed_pending(db_path=db)
    _all(db)
    assert vector_search(_vec("みかん"), db_path=db)[0]["distance"] < 0.1


def test_pieces_are_removed_with_the_pair(db):
    _save(db, "質問です", LONG)
    _all(db)
    conn = _get_conn(db)
    conn.execute("DELETE FROM memories")
    conn.commit()
    conn.close()
    assert _rows(db) == []


def test_reply_grown_while_embedding_gets_no_stale_piece(db, fake_embedder):
    """続きを作っている間に返答が伸びたら、古い文の続きを付けない。次の回で付く"""
    _save(db, "質問です", LONG)
    real = fake_embedder.embed

    def embed(texts):
        save_chunks_text_only([{"session_id": "s", "project": "C:/p", "user": "質問です", "assistant": LONG + "続き", "timestamp": "t1"}], db)
        return real(texts)

    fake_embedder.embed = embed
    assert embed_pieces(db_path=db) == 0 and _rows(db) == []
    fake_embedder.embed = real
    embed_pending(db_path=db)
    assert embed_pieces(db_path=db) > 0


def test_unembedded_pair_is_left_alone(db):
    """先頭のベクトルがまだ無い組には、続きを作らない"""
    save_chunks_text_only([{"session_id": "s", "project": "C:/p", "user": "質問です", "assistant": LONG, "timestamp": "t1"}], db)
    assert embed_pieces(db_path=db) == 0 and _rows(db) == []


def test_unembedded_pair_is_not_even_embedded(db, fake_embedder):
    """先頭のベクトルがまだ無い組のために、モデルを動かさない（付けられないので無駄になる）"""
    save_chunks_text_only([{"session_id": "s", "project": "C:/p", "user": "質問です", "assistant": LONG, "timestamp": "t1"}], db)
    embed_pieces(db_path=db)
    assert fake_embedder.calls == []


def test_mark_means_not_looked_at_again(db, monkeypatch):
    """区切る物の無い組は、一度調べたら二度と調べない"""
    _save(db, "質問です", "あ" * 1995)
    _all(db)
    seen = []
    real = storage._split_reply
    monkeypatch.setattr(storage, "_split_reply", lambda *a: (seen.append(a), real(*a))[1])
    _all(db)
    assert seen == [] and _rows(db) == [(1, -1, 1)]


def test_limit_and_progress(db):
    """一度に作る数に上限があり、残りは次の回に進む。新しい組から作る"""
    for i in range(6):
        _save(db, f"質問その{i}", LONG, ts=f"t{i}")
    first = embed_pieces(limit=3, db_path=db)
    assert 3 <= first <= 4
    assert max(m for m, _, _ in _rows(db)) == 6
    _all(db)
    assert len({m for m, _, _ in _rows(db)}) == 6


def test_filters_apply_to_pieces(db):
    """期間と作業フォルダの絞り込みが、続きにも効く"""
    _save(db, "質問です", LONG)
    _all(db)
    q = _vec("ぶどう")
    assert vector_search(q, db_path=db, exclude_project="C:/p") == []
    assert vector_search(q, db_path=db, until=1.0) == []
    assert len(vector_search(q, db_path=db, since=1.0)) == 1


def test_limit_of_the_search(db):
    for i in range(5):
        _save(db, f"質問その{i}", LONG, ts=f"t{i}")
    _all(db)
    assert len(vector_search(_vec("ぶどう"), limit=3, db_path=db)) == 3


def test_head_and_pieces_are_merged_in_order(db):
    """先頭だけが当たる組と、続きだけが当たる組が混ざっても、距離の近い順に limit 件だけ出る"""
    for i in range(4):
        _save(db, f"先頭で当たる{i}", "ぶどう" * (i + 1) + "りんご", ts=f"h{i}")
        _save(db, f"続きで当たる{i}", "あ" * 3000 + "ぶどう" * (i + 1) + "みかん", ts=f"p{i}")
    _all(db)
    for limit in (1, 3, 5, 8):
        r = vector_search(_vec("ぶどう"), limit=limit, db_path=db)
        assert len(r) == limit and len({x["id"] for x in r}) == limit
        assert [x["distance"] for x in r] == sorted(x["distance"] for x in r)
    top = {x["user_text"][:2] for x in vector_search(_vec("ぶどう"), limit=4, db_path=db)}
    assert top == {"先頭", "続き"}


def test_database_without_the_table_works(db):
    """続きの表の無いDBでも、保存・ベクトル化・検索が今までどおり動く"""
    conn = _get_conn(db)
    for t in ("memory_vectors_au", "memory_vectors_ad"):
        conn.execute(f"DROP TRIGGER {t}")
    conn.execute("DROP TABLE memory_vectors")
    conn.commit()
    conn.close()
    _save(db, "質問です", LONG)
    assert embed_pieces(db_path=db) == 0
    assert vector_search(_vec("りんご"), db_path=db)[0]["distance"] < 0.1
    init_db(db)
    _all(db)
    assert vector_search(_vec("ぶどう"), db_path=db)[0]["distance"] < 0.1


def test_old_code_can_still_write(db):
    """表とトリガーのあるDBに、この表を知らない書き方で書いても壊れない"""
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO memories (session_id, user_text, assistant_text, timestamp, created_at) VALUES ('x', 'a', 'b', 't', 1)")
    conn.execute("UPDATE memories SET assistant_text = 'c'")
    conn.execute("DELETE FROM memories")
    conn.commit()
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


@pytest.mark.parametrize("user", ["<task-notification>x", "Base directory for this skill: x", "現在のセッションを session_log として", "  <command-name>/sl"])
def test_not_typed_rows_are_not_split(user):
    assert _split_reply("p", user, "あ" * 9000) == []


@pytest.mark.parametrize("ulen", [1, 150, 250, 1500, 1980, 1990, 2000, 2500, 50000])
@pytest.mark.parametrize("alen", [0, 99, 100, 101, 450, 1700, 2000, 2101, 3600, 3700, 9000, 21000])
def test_pieces_cover_the_unread_reply(ulen, alen):
    """読まれていない返答が、上限まで隙間なく区切りに入る。どの区切りも2,000字以内で、発言の本文は入らない"""
    user = "う" * ulen
    reply = "".join(chr(0x4E00 + i % 20000) for i in range(alen))
    pieces = _split_reply("p", user, reply)
    head = storage._doc_head("p")
    read = max(0, 2000 - len(head) - ulen - 1)          # 先頭のベクトルが読んだ返答の字数
    unread = reply[read:]
    if len(unread) < 100:
        assert pieces == []
        return
    lead = f"{head}{user[:200]}\n…\n"
    assert all(p.startswith(lead) and len(p) <= 2000 for p in pieces) and len(pieces) <= 12
    got = ""
    for p in pieces:
        part = p[len(lead):]
        assert set(part) <= set(reply)                   # 貼り付けの本文は入らない
        at = reply.find(part[:50]) if alen <= 20000 else None
        if at is not None:
            got = (got or reply[:at])
            assert at <= len(got)                        # 隙間が無い
            got = reply[:at] + part
    if alen <= 20000 and len(pieces) < 12:
        assert got == reply                              # 最後まで入る


def test_first_piece_overlaps_what_the_head_read():
    """最初の区切りは、先頭のベクトルが読んだ所の200字手前から始まる（切れ目の文を落とさない）"""
    user = "質問です"
    reply = "".join(chr(0x4E00 + i) for i in range(5000))
    piece = _split_reply("p", user, reply)[0]
    body = piece.split("\n…\n", 1)[1]
    read = 2000 - len(storage._doc_head("p")) - len(user) - 1
    assert reply.find(body[:30]) == read - 200
    second = _split_reply("p", user, reply)[1].split("\n…\n", 1)[1]
    assert second.startswith(body[-200:])


def test_absurdly_long_folder_name_does_not_loop():
    assert _split_reply("p" * 5000, "質問", "あ" * 9000) == []


def test_daemon_makes_pieces_after_embedding(db, monkeypatch):
    """daemon は、ベクトル化の返事を返した後に、続きも作る。失敗しても返事には影響しない"""
    import daemon
    started = []
    monkeypatch.setattr(daemon.threading, "Thread", lambda target, kwargs, daemon: types.SimpleNamespace(start=lambda: (started.append(1), target(**kwargs))))
    _save(db, "質問です", LONG)
    assert daemon._embed_pending(batch_size=10, db_path=db) == 0
    assert started and any(p >= 0 for _, p, _ in _rows(db))
    monkeypatch.setattr(storage, "embed_pieces", lambda **k: 1 / 0)
    assert daemon._embed_pending(batch_size=10, db_path=db) == 0
    assert not daemon._PIECES_LOCK.locked()


def test_daemon_does_not_take_another_database():
    """daemon は普段のDBだけを扱い、別のDBを指す要求は、黙って無視せずに断る"""
    import daemon
    from pydantic import ValidationError
    assert daemon.EmbedPendingRequest(batch_size=5).batch_size == 5
    with pytest.raises(ValidationError):
        daemon.EmbedPendingRequest(batch_size=5, db_path="D:/other/memory.db")
    assert not hasattr(daemon, "_ALLOWED_DB_PATHS")
