"""
daemon.py - sui-memory 常駐 HTTP サーバ

目的:
- /sr 等の手動操作で「使い捨て python プロセス」を毎回立ち上げるコストを削減
- ruri モデル + sentence-transformers + torch を**起動時に1回だけ**ロード
- 以降は HTTP リクエストで数百 ms で応答する

エンドポイント:
- GET  /health           — 生存確認（モデルロード状態含む）
- POST /save_session     — 最新セッションの jsonl をチャンク化して保存 + ベクトル化
- POST /embed_pending    — embedding=NULL のチャンクを一括ベクトル化
- POST /save_and_embed   — 上記2つをまとめて実行（kizami の自動/sl の巡回が使う）
- POST /search_recent    — 直近7日のハイブリッド検索（kizami の関連メモリ注入が使う）

ポート: 7766（環境変数 SUI_MEMORY_DAEMON_PORT で上書き可）
バインド: 127.0.0.1（ローカル限定・外部公開しない）

起動方法:
    uv run --directory <sui-memory の場所> python -m src.daemon
    （scripts/spawn_daemon.ps1 と kizami の injector がこの形で立ち上げる）

クライアント側:
- GET /health で 200 が返れば生存
- 手動の /sr と /sl の末尾は POST /embed_pending（保存は毎ターンの StopHook が済ませている）
- kizami の自動/sl の巡回は、会話のパスを明示して POST /save_and_embed
- 接続できない時は、立ち上げて待つか、次の機会に回す

設計:
- ruri モデル + DB は module-level に保持（preload）
- 各エンドポイントは既存の chunker.load_chunks / storage.* を再利用
- ベクトル化は一度に一つだけ走らせる（_EMBED_LOCK）。重なった要求は順番を待ち、残りだけを処理する
"""

from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

# パッケージ内部 import を有効にする
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

# 起動時にモデルプリロード
import chunker
import storage
import embedder
import retriever


# ---------------------------------------------------------------------------
# モジュールレベル状態（プリロード）
# ---------------------------------------------------------------------------

_DAEMON_STARTED_AT: float = 0.0
_DAEMON_VERSION: str = "1.1.0"

# 環境変数 SUI_MEMORY_SHUTDOWN_AFTER=1 で起動された場合、
# /save_and_embed や /embed_pending の処理完了後に自動で exit する。
# これは /sr が「使い捨て daemon」としてオンデマンド起動するためのフラグ。
# 既存の daemon を別用途で立てている場合は環境変数なしで起動するので影響しない。
_SHUTDOWN_AFTER_REQUEST: bool = os.getenv("SUI_MEMORY_SHUTDOWN_AFTER", "0") == "1"

# 環境変数 SUI_MEMORY_IDLE_TIMEOUT=<秒> で起動された場合、モデルを1回だけロードして
# 常駐し、その秒数だけリクエストが無ければ自動 exit する（常駐 + アイドルタイムアウト）。
# これにより /sr を連続で叩くと2回目以降は温まった daemon が即応答し、
# 無操作が続けば 1.2GB のモデルを抱えたまま居座らずに解放される。
# SHUTDOWN_AFTER（1リクエストで即 exit）とは排他的な2つの運用モード。
_IDLE_TIMEOUT: float = float(os.getenv("SUI_MEMORY_IDLE_TIMEOUT", "0") or "0")

# 最終リクエスト時刻（アイドル判定用）。ミドルウェアが毎リクエスト更新する。
_LAST_REQUEST_AT: float = 0.0


def _start_idle_watchdog() -> None:
    """SUI_MEMORY_IDLE_TIMEOUT>0 のとき、無操作が続いたら daemon を自動終了する監視スレッド。"""
    if _IDLE_TIMEOUT <= 0:
        return

    def _run():
        # チェック間隔はタイムアウトの1/4程度（最大30秒・最小5秒）
        interval = max(5.0, min(30.0, _IDLE_TIMEOUT / 4))
        while True:
            time.sleep(interval)
            if time.time() - _LAST_REQUEST_AT > _IDLE_TIMEOUT:
                os._exit(0)

    threading.Thread(target=_run, daemon=True).start()


def _delayed_shutdown(delay_sec: float = 0.5) -> None:
    """応答が送り返されたあとに daemon プロセスを終了する。

    クライアントが応答を受け取り終わる前に exit するとレスポンスが届かないため、
    別スレッドで短い遅延後に os._exit(0) を呼ぶ。
    """
    def _run():
        time.sleep(delay_sec)
        os._exit(0)
    threading.Thread(target=_run, daemon=True).start()


def _preload() -> None:
    """起動時に DB 初期化 + ruri モデルをメモリにロードする。

    ここで時間のかかる import + モデルロードを終わらせれば、以降の HTTP リクエストは
    ベクトル化処理本体のみで数百 ms で応答する。
    """
    global _DAEMON_STARTED_AT, _LAST_REQUEST_AT
    storage.init_db()
    # SentenceTransformer のシングルトンロード（chunker / embedder / retriever 全てで共有）
    embedder.get_embedder()
    _DAEMON_STARTED_AT = time.time()
    _LAST_REQUEST_AT = time.time()
    _start_idle_watchdog()


@asynccontextmanager
async def _lifespan(app: FastAPI):
    _preload()
    yield


app = FastAPI(title="sui-memory daemon", version=_DAEMON_VERSION, lifespan=_lifespan)


# 受け付ける宛先名（Host ヘッダのホスト部）。127.0.0.1 で待ち受けていても、
# 外のサイトが自分の名前を 127.0.0.1 に向け直す手口（DNS リバインディング）を使うと、
# ブラウザ経由でこの daemon を叩いて会話の中身（/search_recent）を読み出せてしまう。
# その場合の Host は外のサイトの名前になるので、ここで断る（2026-11-23）。
_ALLOWED_HOSTS = {"127.0.0.1", "localhost"}


@app.middleware("http")
async def _touch_idle(request, call_next):
    """宛先名を確かめ、毎リクエストでアイドルタイマーを更新する（IDLE_TIMEOUT モードの自動終了判定用）。"""
    global _LAST_REQUEST_AT
    host = request.headers.get("host", "").rsplit(":", 1)[0].strip("[]").lower()
    # ブラウザ発の要求も断る。外のページが Host を 127.0.0.1 のまま送ってくると上の確認は通るが、
    # 返事は読めなくても保存やベクトル化を勝手に走らせられる（CSRF）。ブラウザは必ず Origin か
    # Sec-Fetch-Site を付け、kizami・巡回・/sr（urllib・Invoke-RestMethod・curl）は付けない（2026-11-23）
    from_browser = (
        "origin" in request.headers
        or request.headers.get("sec-fetch-site", "none").lower() != "none"
    )
    # 見出しを付けない古いブラウザへの備え：POST は JSON と宣言された要求だけ受け付ける。
    # ブラウザは JSON と宣言した要求を、事前確認（CORS プリフライト）なしでは他サイトへ送れず、
    # この daemon は事前確認に応じないので、見出しの有無に関係なくブラウザからは届かない
    not_json_post = (
        request.method == "POST"
        and not request.headers.get("content-type", "").lower().startswith("application/json")
    )
    if host not in _ALLOWED_HOSTS or from_browser or not_json_post:
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    _LAST_REQUEST_AT = time.time()
    return await call_next(request)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    ok: bool
    version: str
    started_at: float
    uptime_sec: float
    db_path: str
    model_loaded: bool


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(
        ok=True,
        version=_DAEMON_VERSION,
        started_at=_DAEMON_STARTED_AT,
        uptime_sec=time.time() - _DAEMON_STARTED_AT,
        db_path=str(storage.DB_PATH),
        model_loaded=embedder._embedder is not None,
    )


# ---------------------------------------------------------------------------
# Save current session (jsonl → chunk → DB)
# ---------------------------------------------------------------------------


class SaveSessionRequest(BaseModel):
    # 任意のセッションファイルパス（省略時は projects/ から最新を自動検出）
    transcript_path: Optional[str] = None


class SaveSessionResponse(BaseModel):
    inserted: int
    skipped: int
    transcript: str


def _is_auto_sl_fork(path: Path) -> bool:
    """
    kizami の自動/sl が作った会話の写しか。写しは先頭近くに、撃たれた指示文の受付行を持つ
    （判定は kizami の idle_sl_watcher.ps1 の Test-IsAutoSlFork と同じ）。
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for _, line in zip(range(40), f):
                head = line[:800]
                if '"type":"queue-operation"' in head and '"content":"/sl。対象=' in head:
                    return True
    except OSError:
        pass
    return False


def _find_latest_transcript() -> Optional[Path]:
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        return None
    # subagents\ 配下はサブエージェントの使い捨てtranscript＝本線の会話ではないので除外
    # （サブエージェント終了直後に/srを撃つと最新mtimeがそちらになり誤保存する・2026-07-22実害）
    jsonl_files = [p for p in projects_dir.rglob("*.jsonl")
                   if p.stat().st_size > 0 and "subagents" not in p.parts]
    # 新しい順に見て、自動/sl の写しでない最初の物を返す（写しを保存すると、同じ会話が二重に入る）
    for p in sorted(jsonl_files, key=lambda p: p.stat().st_mtime, reverse=True):
        if not _is_auto_sl_fork(p):
            return p
    return None


@app.post("/save_session", response_model=SaveSessionResponse)
def save_session(req: SaveSessionRequest) -> SaveSessionResponse:
    if req.transcript_path:
        path = Path(req.transcript_path)
        if not path.exists():
            raise HTTPException(404, f"transcript not found: {req.transcript_path}")
    else:
        path = _find_latest_transcript()
        if path is None:
            raise HTTPException(404, "no transcript found in ~/.claude/projects")

    chunks = chunker.load_chunks(str(path))
    if not chunks:
        return SaveSessionResponse(inserted=0, skipped=0, transcript=path.name)

    inserted = storage.save_chunks_text_only(chunks)
    skipped = len(chunks) - inserted
    return SaveSessionResponse(inserted=inserted, skipped=skipped, transcript=path.name)


# ---------------------------------------------------------------------------
# Embed pending (NULL embedding rows)
# ---------------------------------------------------------------------------


# ベクトル化は一度に一つだけ。kizami は未処理が溜まっている間、発言のたびに頼んでくるので、
# 重ねて走らせると同じ行を何度もベクトル化してしまう
_EMBED_LOCK = threading.Lock()


def _embed_pending(**kwargs) -> int:
    """順番を待ってから storage.embed_pending を呼ぶ。終わったら、長い返答の続きも裏で作る。"""
    with _EMBED_LOCK:
        embedded = storage.embed_pending(**kwargs)
    # 続きは一つ数秒かかることがあるので、返事を待たせない
    threading.Thread(target=_embed_pieces, kwargs={"db_path": kwargs.get("db_path", storage.DB_PATH)}, daemon=True).start()
    return embedded


# 続きのベクトル化が走っている間に重ねて始めないための錠
_PIECES_LOCK = threading.Lock()


def _embed_pieces(db_path: Path) -> None:
    """長い返答の続きをベクトル化する。一度に少しずつ進め、残りは次の要求の時に進める。"""
    if not _PIECES_LOCK.acquire(blocking=False):
        return
    try:
        # 少しずつ作り、そのつど錠を放す。まとめて作ると、次の要求（保存や /sr）がその間ずっと待たされる。
        # 放した直後に取り直すと待っている要求に順番が回らないので、間を空ける
        for _ in range(10):
            with _EMBED_LOCK:
                made = storage.embed_pieces(limit=4, db_path=db_path)
            if not made:
                break
            time.sleep(0.05)
    except Exception as e:
        print(f"[daemon] 続きのベクトル化に失敗: {e}", file=sys.stderr)
    finally:
        _PIECES_LOCK.release()


class EmbedPendingRequest(BaseModel):
    # 下限が無いと、負の数が SQL の LIMIT に渡り「制限なし」になる
    batch_size: int = Field(default=100, ge=1, le=1000)
    # 知らない項目の付いた要求は断る。以前は db_path で別のDBを指せた。黙って無視すると、
    # 別のDBを頼んだつもりの相手に、普段のDBをベクトル化して「済んだ」と返すことになる
    model_config = ConfigDict(extra="forbid")


class EmbedPendingResponse(BaseModel):
    embedded: int


@app.post("/embed_pending", response_model=EmbedPendingResponse)
def embed_pending_endpoint(req: EmbedPendingRequest) -> EmbedPendingResponse:
    """埋め込み未完了レコードをベクトル化する。

    NOTE: このエンドポイントは `_SHUTDOWN_AFTER_REQUEST` を発火させない。
    /embed_pending は常時動作するクライアントから繰り返し叩かれる
    用途で、Claude /sr のオンデマンド起動 daemon（SHUTDOWN_AFTER=1）と
    ニアミスすると daemon が落ちて以後 fallback 経路に張り付く事故になるため。
    daemon の自動 exit は /save_and_embed のみ反応する設計。
    """
    embedded = _embed_pending(batch_size=req.batch_size)
    return EmbedPendingResponse(embedded=embedded)


# ---------------------------------------------------------------------------
# Search（kizami の関連メモリ注入用・2026-11-23）
# ---------------------------------------------------------------------------
# kizami の injector は発言のたびに新しいプロセスで立ち上がる。そこで検索すると、
# 毎回モデル（約1.2GB）を読み込み直して約9秒かかっていた（実測 8.6秒・9.0秒）。
# モデルを読み込み済みの daemon に検索だけを頼めば、その読み込みが消える。


class SearchRecentRequest(BaseModel):
    query: str
    limit: int = Field(default=5, ge=1, le=retriever.MAX_CANDIDATES)
    exclude_project: Optional[str] = None


class SearchRecentResponse(BaseModel):
    memories: list[dict]


@app.post("/search_recent", response_model=SearchRecentResponse)
def search_recent_endpoint(req: SearchRecentRequest) -> SearchRecentResponse:
    """直近7日のハイブリッド検索（retriever.search_recent と同じ結果）を返す。

    自動 exit（SHUTDOWN_AFTER）は発火させない。アイドルタイマーはミドルウェアが更新する。
    """
    memories = retriever.search_recent(
        req.query, limit=req.limit, exclude_project=req.exclude_project
    )
    return SearchRecentResponse(memories=memories)


# ---------------------------------------------------------------------------
# Save & embed (/sr 相当・1 リクエストで完結)
# ---------------------------------------------------------------------------


class SaveAndEmbedRequest(BaseModel):
    transcript_path: Optional[str] = None
    batch_size: int = Field(default=100, ge=1, le=1000)


class SaveAndEmbedResponse(BaseModel):
    inserted: int
    skipped: int
    embedded: int
    transcript: str


@app.post("/save_and_embed", response_model=SaveAndEmbedResponse)
def save_and_embed(req: SaveAndEmbedRequest) -> SaveAndEmbedResponse:
    """/sr スキルが呼ぶエンドポイント。最新セッション保存 + 未ベクトル化分の処理を 1 回で行う。

    SUI_MEMORY_SHUTDOWN_AFTER=1 で起動された daemon は、このレスポンス送信後に自動 exit する
    （/sr のオンデマンド起動用途）。
    """
    save_req = SaveSessionRequest(transcript_path=req.transcript_path)
    save_resp = save_session(save_req)
    embedded = _embed_pending(batch_size=req.batch_size)
    if _SHUTDOWN_AFTER_REQUEST:
        _delayed_shutdown()
    return SaveAndEmbedResponse(
        inserted=save_resp.inserted,
        skipped=save_resp.skipped,
        embedded=embedded,
        transcript=save_resp.transcript,
    )


# ---------------------------------------------------------------------------
# CLI: スタンドアロン起動
# ---------------------------------------------------------------------------


def _run() -> None:
    """`python -m daemon` 用の uvicorn 起動エントリーポイント。"""
    import uvicorn
    port = int(os.getenv("SUI_MEMORY_DAEMON_PORT", "7766"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    _run()
