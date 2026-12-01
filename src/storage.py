"""
storage.py - チャンクをSQLiteに保存・取得するモジュール
DBファイルは ~/.sui-memory/memory.db に配置する
"""

import re
import sqlite3
import struct
import time
from pathlib import Path

import sqlite_vec

from chunker import _COMMAND_PREFIXES, _CONTEXT_SUMMARY_PREFIXES, _SYSTEM_PREFIXES
from redact import redact

# DBファイルのデフォルトパス
DB_PATH = Path.home() / ".sui-memory" / "memory.db"


def _get_conn(db_path: Path = DB_PATH) -> sqlite3.Connection:
    """
    SQLite接続を返す。
    DBディレクトリが存在しない場合は自動作成する。
    sqlite-vec拡張をロードしてベクトル検索を有効化する。
    WALモードを有効化し、並行アクセス時のロック競合に備えて5秒のbusyタイムアウトを設定する。
    （StopHookのasync実行と/srの同時実行で SQLITE_BUSY にならないようにするため）
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # timeout=5.0: ロック競合時に最大5秒リトライしてからエラー（デフォルトは0秒=即失敗）
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    # sqlite-vec拡張をロード（ベクトル検索に必要）
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    # WALモード: 並行read/writeに強く、書き込みが他のreaderをブロックしない
    conn.execute("PRAGMA journal_mode=WAL")
    # カラム名でアクセスできるようにする
    conn.row_factory = sqlite3.Row
    return conn


def _vec_to_blob(vec: list[float]) -> bytes:
    """float のリストをSQLite BLOB（バイナリ）に変換する"""
    return struct.pack(f"{len(vec)}f", *vec)


def _blob_to_vec(blob: bytes) -> list[float]:
    """SQLite BLOB（バイナリ）を float のリストに変換する"""
    n = len(blob) // 4  # float32 = 4バイト
    return list(struct.unpack(f"{n}f", blob))


def init_db(db_path: Path = DB_PATH) -> None:
    """
    DBとテーブルを初期化する。
    既にテーブルが存在する場合はスキップする（CREATE TABLE IF NOT EXISTS）。
    embeddingカラム・project_nameカラムが未追加の場合はALTER TABLEでマイグレーションする。
    """
    conn = _get_conn(db_path)
    try:
        cur = conn.cursor()

        # メモリ本体テーブル（embeddingカラムはマイグレーションで追加）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id    TEXT    NOT NULL,
                project       TEXT,
                user_text     TEXT    NOT NULL,
                assistant_text TEXT   NOT NULL,
                timestamp     TEXT    NOT NULL,
                created_at    REAL    NOT NULL
            )
        """)

        # カラム追加マイグレーション（既存DBに不足カラムを追加）
        cur.execute("PRAGMA table_info(memories)")
        columns = {row["name"] for row in cur.fetchall()}
        if "embedding" not in columns:
            cur.execute("ALTER TABLE memories ADD COLUMN embedding BLOB")
        if "project_name" not in columns:
            # プロジェクトパスの末尾ディレクトリ名（例: "my-app"）
            cur.execute("ALTER TABLE memories ADD COLUMN project_name TEXT")

        # FTS5全文検索インデックス（trigramトークナイザーで部分一致対応）
        cur.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                user_text,
                assistant_text,
                content=memories,
                content_rowid=id,
                tokenize='trigram'
            )
        """)

        # FTS5の自動同期トリガー（INSERT時）
        cur.execute("""
            CREATE TRIGGER IF NOT EXISTS memories_ai
            AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, user_text, assistant_text)
                VALUES (new.id, new.user_text, new.assistant_text);
            END
        """)

        # FTS5の自動同期トリガー（DELETE時）
        cur.execute("""
            CREATE TRIGGER IF NOT EXISTS memories_ad
            AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, user_text, assistant_text)
                VALUES ('delete', old.id, old.user_text, old.assistant_text);
            END
        """)

        # FTS5の自動同期トリガー（UPDATE時）
        cur.execute("""
            CREATE TRIGGER IF NOT EXISTS memories_au
            AFTER UPDATE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, user_text, assistant_text)
                VALUES ('delete', old.id, old.user_text, old.assistant_text);
                INSERT INTO memories_fts(rowid, user_text, assistant_text)
                VALUES (new.id, new.user_text, new.assistant_text);
            END
        """)

        # 長い返答の続きのベクトル（2026-11-30）。memories.embedding は組の先頭 2,000 字だけなので、
        # 返答の残りを区切って、区切りごとに一つ持つ。
        # 元の検索に戻す時は、表だけでなくトリガーも消す。表だけ消すと、伸びた返答の保存と行の削除が失敗する：
        #   DROP TRIGGER memory_vectors_au; DROP TRIGGER memory_vectors_ad; DROP TABLE memory_vectors;
        # piece=-1 でベクトルの無い行は、「区切る物が無いと確かめた」印
        cur.execute("""
            CREATE TABLE IF NOT EXISTS memory_vectors (
                memory_id INTEGER NOT NULL,
                piece     INTEGER NOT NULL,
                embedding BLOB,
                PRIMARY KEY (memory_id, piece)
            ) WITHOUT ROWID
        """)
        # 文が変わった・消えた時は、古い文のベクトルを残さない
        cur.execute("""
            CREATE TRIGGER IF NOT EXISTS memory_vectors_au
            AFTER UPDATE OF user_text, assistant_text, project_name ON memories BEGIN
                DELETE FROM memory_vectors WHERE memory_id = old.id;
            END
        """)
        cur.execute("""
            CREATE TRIGGER IF NOT EXISTS memory_vectors_ad
            AFTER DELETE ON memories BEGIN
                DELETE FROM memory_vectors WHERE memory_id = old.id;
            END
        """)

        # 重複チェック（_build_to_insert）の高速化用インデックス。
        # これが無いと (session_id, timestamp) の照会がチャンク1件ごとに
        # memoriesテーブル（embedding BLOB込み）のフルスキャンになる
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_memories_session_timestamp
            ON memories(session_id, timestamp)
        """)
        # 写しの会話（別の会話IDで同じ発言）を見分ける照会（_build_to_insert）用
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_memories_timestamp
            ON memories(timestamp)
        """)

        conn.commit()
    finally:
        conn.close()


def _extract_project_name(project: str) -> str:
    """
    プロジェクトパスの末尾ディレクトリ名を返す。
    例: "C:\\Users\\me\\Documents\\my-app" → "my-app"
    空パスや解析失敗時は空文字を返す。
    """
    if not project:
        return ""
    try:
        return Path(project).name
    except Exception:
        return ""


# Claude Code の記録の時刻の形（例: 2026-11-30T07:43:00.123Z）
_MILLIS_RE = re.compile(r"T\d{2}:\d{2}:\d{2}\.\d{3,}Z$")


def _build_to_insert(cur, chunks: list[dict]) -> tuple[list[dict], list[str]]:
    """
    チャンクリストから新規保存対象を絞り込む共通処理。
    (session_id, timestamp) の組み合わせでDBと重複チェックする。
    時刻と発言が同じ物が別の会話IDで既にあれば、会話の写し（--fork-session 等）なので入れない。
    戻り値: (to_insert, project_names)
    """
    to_insert = []
    for chunk in chunks:
        session_id = chunk.get("session_id", "")
        timestamp  = chunk.get("timestamp") or ""
        cur.execute(
            "SELECT COUNT(*) FROM memories WHERE session_id = ? AND timestamp = ?",
            (session_id, timestamp)
        )
        if cur.fetchone()[0] > 0:
            continue
        # 時刻がミリ秒まであるので、発言も同じなら偶然の一致ではない。
        # 秒までの時刻を渡す呼び出し元では、別の人が同じ秒に同じ挨拶を
        # 打つことがありうるので、この判定をしない
        user = chunk.get("user", "")
        if _MILLIS_RE.search(timestamp) and any(
            # 保存済みの方は、前の発言がつながって頭に伸びていることがある（chunker の _start）
            row[0] == user or row[0].endswith("\n" + user)
            for row in cur.execute("SELECT user_text FROM memories WHERE timestamp = ?", (timestamp,))
        ):
            continue
        to_insert.append(chunk)

    project_names = [
        _extract_project_name(chunk.get("project", ""))
        for chunk in to_insert
    ]
    return to_insert, project_names


def _extend_saved(cur, chunks: list[dict]) -> int:
    """
    保存済みの組の返答が伸びていたら、伸びた返答で置き換える（2026-11-30）。

    裏処理の完了通知は組を閉じないので、通知の後に書かれた返答は元の質問の組に足される。
    ところが元の組は、通知が来る前のStopフックで保存済みになっている。重複の判定は
    会話IDと時刻だけなので、置き換えないと、通知の後の返答（調べた結果など）が残らない。

    置き換えるのは「今の返答が、保存済みの返答の続きになっている」時だけ。
    短くなった・書き換わった場合は触らない。ベクトルは古い文のものなので NULL に戻す。

    比べるのは、保存済みの文にも今の伏せ字を当ててから。伏せ字を入れる前に保存された行は
    鍵が生のままなので、そのまま比べると続きと分からず、鍵も残り続ける。
    """
    extended = 0
    for chunk in chunks:
        new_user, new_text = chunk.get("user", ""), chunk.get("assistant", "")
        rows = cur.execute(
            "SELECT id, user_text, assistant_text FROM memories WHERE session_id = ? AND timestamp = ?",
            (chunk.get("session_id", ""), chunk.get("timestamp", "")),
        ).fetchall()
        for row in rows:
            if (row["user_text"], row["assistant_text"]) == (new_user, new_text):
                continue  # 変わっていない（ほとんどの組はここで終わる）
            old_user, old_text = redact(row["user_text"]), redact(row["assistant_text"])
            # 発言が同じか、前の発言がつながって伸びた物（chunker の _start を参照）
            same_user = new_user == old_user or new_user.endswith("\n" + old_user)
            if same_user and new_text.startswith(old_text):
                cur.execute(
                    "UPDATE memories SET user_text = ?, assistant_text = ?, embedding = NULL WHERE id = ?",
                    (new_user, new_text, row["id"]),
                )
                extended += 1
    return extended


def save_chunks_text_only(
    chunks: list[dict], db_path: Path = DB_PATH, counts: dict | None = None
) -> int:
    """
    チャンクのテキストのみ保存する（embedding=NULL）。
    StopHookからの高速保存用。embedderを一切呼ばないのでミリ秒で完了する。
    ベクトル化は後から embed_pending() で行う。

    Args:
        chunks: chunker.load_chunks()が返すチャンクのリスト
        db_path: DBファイルのパス
        counts: 渡すと、返答が伸びて置き換えた件数を counts["extended"] に入れる

    Returns:
        実際に挿入した件数
    """
    if not chunks:
        return 0

    conn = _get_conn(db_path)
    inserted = 0
    try:
        cur = conn.cursor()
        # 重複の確認から書き込みまでを一続きにする。フックと daemon が同時に保存すると、
        # 両方が「まだ無い」と見て、同じ組を二重に入れていた
        cur.execute("BEGIN IMMEDIATE")
        extended = _extend_saved(cur, chunks)
        if counts is not None:
            counts["extended"] = extended
        to_insert, project_names = _build_to_insert(cur, chunks)

        saved_at = time.time()

        for chunk, pn in zip(to_insert, project_names):
            cur.execute(
                """
                INSERT INTO memories
                    (session_id, project, project_name, user_text, assistant_text, timestamp, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk.get("session_id", ""),
                    chunk.get("project", ""),
                    pn,
                    chunk.get("user", ""),
                    chunk.get("assistant", ""),
                    chunk.get("timestamp", ""),
                    saved_at,
                ),
            )
            inserted += 1

        conn.commit()
    finally:
        conn.close()

    return inserted


def _doc_head(project_name: str | None) -> str:
    """ベクトル化する文の頭に付ける、作業フォルダの名前"""
    return f"[プロジェクト: {project_name or ''}]\n"


# 続きのベクトルの区切り方
_PIECE_CHARS = 2000     # 一つの区切りの字数（embedder が読む上限と同じ）
_PIECE_OVERLAP = 200    # 切れ目で文が途切れても拾えるよう、前の区切りと重ねる字数
_PIECE_HEAD = 200       # 何の話か分かるよう、各区切りの頭に付ける発言の字数
_PIECE_MIN = 100        # 残りがこれより短ければ区切らない
_MAX_PIECES = 12        # 一つの組で持つ区切りの上限（これより後ろはキーワードでだけ探せる）

# 人が打っていない発言の書き出し。新しい保存には入らないが、古い行に残っている。
# スキルの手順書や貼り付けに続きのベクトルを作ると、数ばかり増えて会話を埋もれさせる
_NOT_TYPED = _SYSTEM_PREFIXES + _COMMAND_PREFIXES + _CONTEXT_SUMMARY_PREFIXES + (
    "/sl。対象=",
    "現在のセッションを session_log",
    "未処理の会話を今すぐベクトル化",
    "現在のセッションのQ&A記録を手動で",
    "sui-memoryのDBからメモリ",
    "指定されたファイルを変換して",
)


def _split_reply(project_name: str | None, user_text: str, assistant_text: str) -> list[str]:
    """
    組の先頭 2,000 字（memories.embedding が表す範囲）に入らなかった返答を、区切って返す。

    発言は区切らない。長い発言はほとんどが貼り付けで、探したいのは返答の方なので。
    ただし長い貼り付けの後の返答は、先頭 2,000 字に一字も入っていないことがあり、ここで拾う。
    """
    if user_text.lstrip().startswith(_NOT_TYPED):
        return []
    head = _doc_head(project_name)
    body = f"{user_text}\n{assistant_text}"
    reply_at = len(user_text) + 1
    read_to = _PIECE_CHARS - len(head)      # 先頭のベクトルが読んだ所まで
    if len(body) - max(read_to, reply_at) < _PIECE_MIN:
        return []
    lead = f"{head}{user_text[:_PIECE_HEAD]}\n…\n"
    size = _PIECE_CHARS - len(lead)
    if size <= _PIECE_OVERLAP:
        return []                           # 作業フォルダの名前が異様に長い
    pieces = []
    start = max(read_to - _PIECE_OVERLAP, reply_at)
    while len(pieces) < _MAX_PIECES:
        pieces.append(lead + body[start:start + size])
        if start + size >= len(body):
            break
        start += size - _PIECE_OVERLAP
    return pieces


def embed_pieces(limit: int = 40, db_path: Path = DB_PATH) -> int:
    """
    先頭のベクトルはあるが、続きをまだ調べていない組について、続きのベクトルを作る。
    新しい組から順に、区切りの数の合計が limit に達する所まで進める。

    Returns:
        作った続きのベクトルの数（0なら、やることが残っていない）
    """
    conn = _get_conn(db_path)
    made = 0
    try:
        try:
            rows = conn.execute(
                """
                SELECT m.id, m.project_name, m.user_text, m.assistant_text FROM memories m
                WHERE m.embedding IS NOT NULL
                  AND length(m.user_text) + length(m.assistant_text) > ?
                  AND NOT EXISTS (SELECT 1 FROM memory_vectors v WHERE v.memory_id = m.id)
                ORDER BY m.id DESC LIMIT ?
                """,
                # 作業フォルダの名前の分だけ短い所から見る（正確な判定は _split_reply がする）
                (_PIECE_CHARS - 300, 500),
            ).fetchall()
        except sqlite3.OperationalError:
            return 0    # 続きの表の無いDB（init_db を通っていない）
        todo, none = [], []
        total = 0
        for row in rows:
            pieces = _split_reply(row["project_name"], row["user_text"], row["assistant_text"])
            if not pieces:
                none.append(row)
            elif total < limit:
                todo.append((row, pieces))
                total += len(pieces)
        vectors: list = []
        if todo:
            from embedder import embed
            vectors = embed([p for _, pieces in todo for p in pieces])
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        def _unchanged(row) -> bool:
            # ベクトル化している間に文が変わっていたら付けない（変わった組は次の回に作られる）
            return cur.execute(
                "SELECT 1 FROM memories WHERE id = ? AND user_text = ? AND assistant_text = ? AND embedding IS NOT NULL",
                (row["id"], row["user_text"], row["assistant_text"]),
            ).fetchone() is not None

        i = 0
        for row, pieces in todo:
            part, i = vectors[i:i + len(pieces)], i + len(pieces)
            if not _unchanged(row):
                continue
            for k, vec in enumerate(part):
                cur.execute("INSERT OR REPLACE INTO memory_vectors VALUES (?, ?, ?)", (row["id"], k, _vec_to_blob(vec)))
                made += 1
        for row in none:
            if _unchanged(row):
                cur.execute("INSERT OR REPLACE INTO memory_vectors VALUES (?, -1, NULL)", (row["id"],))
        conn.commit()
    finally:
        conn.close()
    return made


def embed_pending(batch_size: int = 100, db_path: Path = DB_PATH) -> int:
    """
    embedding=NULLのレコードをベクトル化してDBを更新する。
    /sr コマンドや明示的な同期タイミングで呼ぶ遅延ベクトル化。

    Args:
        batch_size: 一度に処理する最大件数（デフォルト100）
        db_path:    DBファイルのパス

    Returns:
        ベクトル化した件数（0件なら処理不要）
    """
    from embedder import embed

    conn = _get_conn(db_path)
    updated = 0
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, project_name, user_text, assistant_text
            FROM memories
            WHERE embedding IS NULL
            LIMIT ?
            """,
            (batch_size,)
        )
        rows = cur.fetchall()

        if not rows:
            return 0

        # project_nameプレフィックスを付加してベクトル化（save_chunksと同じ形式）
        texts = [
            f"{_doc_head(row['project_name'])}{row['user_text']}\n{row['assistant_text']}"
            for row in rows
        ]
        vectors = embed(texts)

        for row, vec in zip(rows, vectors):
            # ベクトル化している間に返答が伸びていたら、付けない（古い文のベクトルになるため）。
            # 伸びた行は NULL のままなので、次の回に新しい文で作られる
            cur.execute(
                """
                UPDATE memories SET embedding = ?
                WHERE id = ? AND user_text = ? AND assistant_text = ?
                """,
                (_vec_to_blob(vec), row["id"], row["user_text"], row["assistant_text"])
            )
            updated += cur.rowcount

        conn.commit()
    finally:
        conn.close()

    return updated


def save_chunks(chunks: list[dict], db_path: Path = DB_PATH) -> int:
    """
    チャンクリストをmemoriesとmemories_ftsに保存する。
    同一session_idのチャンクが既に存在する場合は重複保存しない。
    各チャンクのproject_name + user_text + assistant_textを結合してベクトル化し保存する。

    Args:
        chunks: chunker.load_chunks()が返すチャンクのリスト
        db_path: DBファイルのパス

    Returns:
        実際に挿入した件数
    """
    if not chunks:
        return 0

    # embedderは重いので保存対象チャンクが確定してからロードする
    from embedder import embed

    conn = _get_conn(db_path)
    inserted = 0
    try:
        cur = conn.cursor()
        to_insert, project_names = _build_to_insert(cur, chunks)

        if not to_insert:
            return 0

        # 保存対象チャンクをまとめてベクトル化（バッチ処理で効率化）
        # project_nameをプレフィックスとして付加することで、プロジェクト横断の
        # ベクトル検索精度を向上させる（例: "my-app の Prisma移行" で正しいプロジェクトがヒット）
        texts = [
            f"[プロジェクト: {pn}]\n" + chunk.get("user", "") + "\n" + chunk.get("assistant", "")
            for chunk, pn in zip(to_insert, project_names)
        ]
        vectors = embed(texts)

        # 同一セッション内の全チャンクに同じ保存時刻を使う（時間減衰計算を一貫させる）
        saved_at = time.time()

        for chunk, pn, vec in zip(to_insert, project_names, vectors):
            cur.execute(
                """
                INSERT INTO memories
                    (session_id, project, project_name, user_text, assistant_text, timestamp, created_at, embedding)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk.get("session_id", ""),
                    chunk.get("project", ""),
                    pn,
                    chunk.get("user", ""),
                    chunk.get("assistant", ""),
                    chunk.get("timestamp", ""),
                    saved_at,           # 同一セッションは同一タイムスタンプ
                    _vec_to_blob(vec),  # float32 BLOBとして保存
                ),
            )
            inserted += 1

        conn.commit()
    finally:
        conn.close()

    return inserted


def get_all(limit: int = 1000, db_path: Path = DB_PATH) -> list[dict]:
    """
    memoriesテーブルの全件を取得する（新しい順）。
    embeddingカラムは除外する（/recallの表示用途では不要なBLOBを転送しないため）。

    Args:
        limit: 最大取得件数（デフォルト1000）
        db_path: DBファイルのパス

    Returns:
        テキストフィールドを含むdictのリスト（embeddingは含まない）
    """
    conn = _get_conn(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, session_id, project, project_name,
                   user_text, assistant_text, timestamp, created_at
            FROM memories ORDER BY created_at DESC LIMIT ?
            """,
            (limit,)
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def vector_search(
    query_vec: list[float],
    limit: int = 20,
    db_path: Path = DB_PATH,
    exclude_project: str | None = None,
    since: float | None = None,
    until: float | None = None,
) -> list[dict]:
    """
    sqlite-vecを使ってコサイン類似度でベクトル検索する。

    Args:
        query_vec: embed_query()で生成したクエリベクトル
        limit: 最大取得件数（デフォルト20）
        db_path: DBファイルのパス
        exclude_project: このプロジェクトパスのレコードを除外する（例: 'D:/other-app'）
        since: このUnix timestamp以降のレコードのみ対象にする（時間フィルタをSQL側で適用）。
               ※LIMIT後の後がけフィルタだと、期間外の強マッチが候補枠を食い潰して
               期間内の関連記憶が候補にすら入らない（候補の飢餓）ため、必ずSQL側で絞る
        until: このUnix timestamp以前のレコードのみ対象にする（期間指定検索の上限側）

    Returns:
        類似度の高い順に並んだdictのリスト。
        各dictにはmemoriesの全フィールドと distance（小さいほど類似）が含まれる。
    """
    conn = _get_conn(db_path)
    try:
        cur = conn.cursor()
        # embeddingがNULLのレコードは除外する。条件は動的に組み立てる
        conditions = ["m.embedding IS NOT NULL"]
        params: list = [_vec_to_blob(query_vec)]
        if exclude_project:
            conditions.append("(m.project IS NULL OR m.project != ?)")
            params.append(exclude_project)
        if since is not None:
            conditions.append("m.created_at >= ?")
            params.append(since)
        if until is not None:
            conditions.append("m.created_at <= ?")
            params.append(until)
        params.append(limit)
        cur.execute(
            f"""
            SELECT
                m.id,
                m.session_id,
                m.project,
                m.project_name,
                m.user_text,
                m.assistant_text,
                m.timestamp,
                m.created_at,
                vec_distance_cosine(m.embedding, ?) AS distance
            FROM memories m
            WHERE {" AND ".join(conditions)}
            ORDER BY distance ASC
            LIMIT ?
            """,
            params,
        )
        results = [dict(row) for row in cur.fetchall()]

        # 続きのベクトル。組ごとに一番近い区切りの距離を使う
        try:
            cur.execute(
                f"""
                SELECT
                    m.id, m.session_id, m.project, m.project_name, m.user_text,
                    m.assistant_text, m.timestamp, m.created_at,
                    MIN(vec_distance_cosine(v.embedding, ?)) AS distance
                FROM memory_vectors v JOIN memories m ON m.id = v.memory_id
                WHERE v.embedding IS NOT NULL AND {" AND ".join(conditions)}
                GROUP BY m.id
                ORDER BY distance ASC
                LIMIT ?
                """,
                params,
            )
            extra = [dict(row) for row in cur.fetchall()]
        except sqlite3.OperationalError as e:
            if "memory_vectors" not in str(e):
                raise
            extra = []  # 続きの表の無いDB
        if not extra:
            return results
        # 先頭と続きのどちらでも当たった組は、近い方の距離を残す。
        # どちらも距離の近い順に limit 件取ってあるので、合わせて並べ直せば上位 limit 件は正しい
        best: dict[int, dict] = {}
        for row in results + extra:
            if row["id"] not in best or row["distance"] < best[row["id"]]["distance"]:
                best[row["id"]] = row
        return sorted(best.values(), key=lambda r: r["distance"])[:limit]
    finally:
        conn.close()


# FTS5クエリ用のトークン抽出パターン。
# trigramトークナイザーは3文字未満のフレーズに絶対マッチしない（トリグラムが
# 1つも作れない）ため、3文字以上の連続だけを拾う。日本語の文はスペースで
# 区切られないため、文字種の連続（英数記号・カタカナ・漢字）ごとに切り出す。
# ひらがなの連続は助詞・活用語尾が主でノイズになるため拾わない。
_FTS_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_\-./]{3,}"    # 英数語（sui-memory, recall, v0.2 など）
    r"|[ァ-ヴー]{3,}"           # カタカナ語（スキル, プロジェクト など）
    r"|[一-龥々]{3,}"           # 漢字の連続（全文検索, 時間減衰 など）
)

# 巨大な貼り付けクエリでOR句が際限なく膨らむのを防ぐ上限
_FTS_MAX_TOKENS = 32


def _build_fts_query(query: str) -> str:
    """
    生のクエリ文字列からFTS5のMATCH式を組み立てる。

    文字種の連続を _FTS_TOKEN_RE で切り出し、各トークンをダブルクォートで
    囲んだフレーズとしてORで結合する。ANDだと複数キーワードで全トークンの
    共起を要求してしまい召回率が壊滅する（順位づけはbm25とRRFに任せる）。
    スペースなしの日本語文（kizamiが渡す生プロンプト等）も、これで
    「文全体が1フレーズ→常に0件」にならず語単位でマッチできる。

    抽出結果が空の場合は旧来のスペース分割フレーズにフォールバックする
    （純ひらがなクエリ等。トークン内のダブルクォートは""にエスケープ）。
    """
    tokens: list[str] = []
    for t in _FTS_TOKEN_RE.findall(query):
        if t not in tokens:  # 重複除去（出現順は保持）
            tokens.append(t)
    tokens = tokens[:_FTS_MAX_TOKENS]
    if tokens:
        return " OR ".join(f'"{t}"' for t in tokens)
    # フォールバック: スペース分割の各トークンをフレーズとしてOR結合
    return " OR ".join(
        f'"{t.replace(chr(34), chr(34)+chr(34))}"' for t in query.split() if t
    )


def fts_search(
    query: str,
    limit: int = 20,
    db_path: Path = DB_PATH,
    exclude_project: str | None = None,
    since: float | None = None,
    until: float | None = None,
) -> list[dict]:
    """
    FTS5でキーワード検索する。

    Args:
        query: 検索クエリ文字列
        limit: 最大取得件数（デフォルト20）
        db_path: DBファイルのパス
        exclude_project: このプロジェクトパスのレコードを除外する（例: 'D:/other-app'）
        since: このUnix timestamp以降のレコードのみ対象にする（時間フィルタをSQL側で適用）。
               ※LIMIT後の後がけフィルタだと候補の飢餓が起きるため必ずSQL側で絞る
        until: このUnix timestamp以前のレコードのみ対象にする（期間指定検索の上限側）

    Returns:
        マッチしたrowid・スコア・全フィールドを含むdictのリスト
        （スコアは負値で、絶対値が大きいほど関連性が高い）
    """
    conn = _get_conn(db_path)
    try:
        cur = conn.cursor()
        # MATCH式の組み立ては _build_fts_query に委譲（文字種切り出し＋OR結合）
        escaped_query = _build_fts_query(query)
        if not escaped_query:
            return []
        conditions = ["memories_fts MATCH ?"]
        params: list = [escaped_query]
        if exclude_project:
            conditions.append("(m.project IS NULL OR m.project != ?)")
            params.append(exclude_project)
        if since is not None:
            conditions.append("m.created_at >= ?")
            params.append(since)
        if until is not None:
            conditions.append("m.created_at <= ?")
            params.append(until)
        params.append(limit)
        cur.execute(
            f"""
            SELECT
                m.id,
                m.session_id,
                m.project,
                m.project_name,
                m.user_text,
                m.assistant_text,
                m.timestamp,
                m.created_at,
                rank AS score
            FROM memories_fts
            JOIN memories m ON memories_fts.rowid = m.id
            WHERE {" AND ".join(conditions)}
            ORDER BY rank
            LIMIT ?
            """,
            params,
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()
