"""
test_third_review.py - 三度目の見直しで見つかった穴のテスト（2026-12-01）
"""

import sqlite3
import sys
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest

import storage
from redact import MASK, redact
from storage import init_db, save_chunks_text_only

P = "uAJ0" + "Hkj92uZ39"


@pytest.mark.parametrize("scheme", ["s3", "gs", "S3", "npm", "oci", "docker", "docker-image", "file", "mailto", "tags", "logs", "configs", "profile",
                                    "postgres", "redis", "https"])
def test_login_is_masked_whatever_the_scheme(scheme):
    """書式の名前で、パスワードの付いた URL を見逃さない"""
    assert redact(f"curl {scheme}://user:{P}@db.example.com:5432/app -o x") == f"curl {scheme}://user:{MASK}@db.example.com:5432/app -o x"


@pytest.mark.parametrize("text", [
    f"postgres://a:/{P}@db.example.com/app", f"mysql://a:/{P}@h/app", f"redis://Z:\\{P}@h", f"s3://AK:{P}/abc+def@bucket/x",
    f"profile://C:/{P}@h/x",
])
def test_one_letter_user_is_not_a_drive(text):
    assert P not in redact(text)


@pytest.mark.parametrize("user", ["AKIA" + "IOSFODNN7EXAMPLE", "ghp_" + "A1b2C3d4E5" * 4, "sk-" + "ant-api03-" + "A1b2C3d4E5" * 3,
                                  "ey" + "JhbGciOiJI.eyJzdWIiOiIx.A1b2C3d4E5f6", "利用者", "<user>", MASK, "${USER}", ""])
@pytest.mark.parametrize("scheme", ["postgres", "s3", "https"])
def test_password_is_masked_whatever_the_user(scheme, user):
    """利用者の名前が鍵の形でも、日本語でも、パスワードを見逃さない"""
    out = redact(f"{scheme}://{user}:{P}@db.example.com/app")
    assert P not in out and out.endswith(f":{MASK}@db.example.com/app")


@pytest.mark.parametrize("text", ["http://利用者:パスワード@ホスト の形で書く", "postgres://<user>:<password>@host/db", "「://」の後に:と@が来る形"])
def test_explanations_are_unchanged(text):
    assert redact(text) == text


@pytest.mark.parametrize("text", [
    "file://C:/Users/x@y/a.txt", "FILE://d:\\x\\@types", "(file://C:/a@b)",
    "docker://nginx:1.25@sha256:abcdef", "oci://reg.example.com:5000/app@sha256:" + "cd34" * 16, "s3://bucket:8080/a@b",
])
def test_drives_and_digests_are_unchanged(text):
    assert redact(text) == text


@pytest.mark.parametrize("text,leak", [
    ("GITHUB_" + "TOKEN=Summer(2024)", "Summer"), ("GITHUB_" + "TOKEN=Summer[2024", "Summer"), ("DB_" + "PASSWORD=Summer(2024)", "Summer"),
    ("DB_" + "SECRET=$ABC2024", "ABC2024"),
])
def test_word_and_digits_is_masked(text, leak):
    assert leak not in redact(text)


@pytest.mark.parametrize("text", ["MY_TOKEN=get_token()", "MY_TOKEN=secrets.token_urlsafe(32)", "API_TOKEN=$TOKEN_2", "API_KEY=load(x)"])
def test_calls_and_variables_are_unchanged(text):
    assert redact(text) == text


@pytest.fixture
def slow_embedder(monkeypatch):
    m = types.ModuleType("embedder")
    m.calls = []

    def embed(texts):
        m.calls.append(len(texts))
        time.sleep(0.02 * len(texts))
        return [[0.1] * 4 for _ in texts]
    m.embed = embed
    monkeypatch.setitem(sys.modules, "embedder", m)
    return m


def _fill(db, n):
    init_db(db)
    save_chunks_text_only([{"session_id": "s", "project": "C:/p", "user": f"質問その{i}です", "assistant": f"返答{i} " + "あいうえお" * 1200,
                            "timestamp": f"2026-11-01T00:00:00.{i:03d}Z"} for i in range(n)], db)


def test_next_request_gets_its_turn_between_pieces(tmp_path, slow_embedder):
    """続きを作っている間に来た要求は、全部が済むまで待たされず、途中で順番が回る"""
    import daemon
    db = tmp_path / "m.db"
    _fill(db, 30)
    storage.embed_pending(db_path=db)
    slow_embedder.calls.clear()
    th = threading.Thread(target=daemon._embed_pieces, args=(db,))
    th.start()
    time.sleep(0.05)
    with daemon._EMBED_LOCK:
        assert th.is_alive()           # 続きがまだ残っているうちに、錠が取れた
        done = len(slow_embedder.calls)
    th.join()
    assert 1 <= done < len(slow_embedder.calls)
    assert max(slow_embedder.calls) <= 8   # 一回の量（4個）。一つの返答の途中では切らない


def test_pieces_wait_for_the_lock(tmp_path, slow_embedder):
    """ほかの要求がベクトル化している間は、続きを作らない"""
    import daemon
    db = tmp_path / "m.db"
    _fill(db, 5)
    storage.embed_pending(db_path=db)
    slow_embedder.calls.clear()
    th = threading.Thread(target=daemon._embed_pieces, args=(db,))
    with daemon._EMBED_LOCK:
        th.start()
        time.sleep(0.4)
        assert slow_embedder.calls == []
    th.join()
    assert slow_embedder.calls


def test_one_request_makes_a_bounded_number_of_pieces(tmp_path, slow_embedder):
    """溜まっていても、一つの要求で作る続きには上限がある"""
    import daemon
    db = tmp_path / "m.db"
    _fill(db, 60)
    storage.embed_pending(db_path=db)
    slow_embedder.calls.clear()
    daemon._embed_pieces(db)
    assert len(slow_embedder.calls) == 10
    assert not daemon._PIECES_LOCK.locked() and not daemon._EMBED_LOCK.locked()


def test_no_more_rounds_when_nothing_is_left(tmp_path, slow_embedder, monkeypatch):
    import daemon
    n = []
    monkeypatch.setattr(storage, "embed_pieces", lambda **k: n.append(1) or 0)
    daemon._embed_pieces(tmp_path / "m.db")
    assert len(n) == 1


def test_undo_steps_in_the_note_really_undo(tmp_path, slow_embedder):
    """storage.py に書いた戻し方のとおりにすれば、伸びた返答の保存も削除もできる"""
    src = (Path(__file__).parent.parent / "src" / "storage.py").read_text(encoding="utf-8")
    sql = next(line for line in src.splitlines() if "DROP TRIGGER" in line).strip().lstrip("# ")
    db = tmp_path / "m.db"
    _fill(db, 2)
    conn = sqlite3.connect(db)
    conn.executescript(sql)
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'memory_vectors%'").fetchall()
    conn.execute("UPDATE memories SET assistant_text = assistant_text || 'x'")
    conn.execute("DELETE FROM memories WHERE id = 1")
    conn.commit()
    conn.close()
