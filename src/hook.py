"""
hook.py - Claude CodeのStopHookから呼ばれるエントリーポイント。
transcriptを読み込んでメモリDBに保存する。
（HANDOVER.md の自動生成は 2026-11-30 に廃止。作業フォルダの手書きの HANDOVER.md を
返答のたびに上書きしてしまうため。）

stdinからJSON形式でフック情報を受け取り、transcript_pathを取得して処理する。
stdoutには何も出力しない（Claude Codeがstdoutを解釈するため）。
例外が発生してもstderrにログを出して正常終了する（Claude Codeの動作を止めないため）。
"""

import json
import os
import sys
from pathlib import Path

# Windowsのcp932問題を回避するためstdout/stderrをUTF-8に再設定する
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# srcパッケージとして実行される場合とスクリプト直接実行の両方に対応
_src_dir = Path(__file__).parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

from chunker import load_chunks
from storage import init_db, save_chunks_text_only

# ベクトル化はこのフックではやらない（毎ターン約1.2GBのモデル読み込みになるため）。
# 担当＝kizamiの自動/sl巡回（idle_sl_watcher）と手動の/sr（2026-11-23 整理）。

# kizamiの自動/slは、元の会話の写し（--fork-session）の中で/slを撃つ。
# 写しの中でもこのフックが動くと、元の会話の複製が別の会話IDで保存されて検索に二重に出る。
# 巡回は写しを撃つ間だけこの環境変数を立てるので、立っていたら何もしない（2026-11-23）。
_AUTO_SL_FORK_ENV = "KIZAMI_AUTO_SL_FORK"


def _log(message: str) -> None:
    """stderrにフォーマット済みログを出力する（stdoutは使わない）"""
    print(f"[sui-memory] {message}", file=sys.stderr)


def main() -> None:
    """
    StopHookのエントリーポイント。
    stdinからJSONを読み込み、transcript_pathのtranscriptをメモリDBに保存する。
    """
    # 自動/slの写しの中なら何もしない（元の会話は元のセッションのフックが保存している）
    if os.environ.get(_AUTO_SL_FORK_ENV) == "1":
        return

    try:
        # stdinからフック情報を読み込む（バイト読みでサロゲート問題を回避）
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        hook_data = json.loads(raw)
        transcript_path = hook_data.get("transcript_path", "")

        if not transcript_path:
            _log("transcript_pathが見つかりません。スキップします。")
            return

        # transcriptファイルの存在確認
        path = Path(transcript_path)
        if not path.exists():
            _log(f"警告: transcriptファイルが存在しません: {transcript_path}")
            return

        # transcriptをQ&Aチャンクに分割
        chunks = load_chunks(str(path))

        if not chunks:
            _log("チャンクが0件のため保存をスキップします。")
            return

        # DBを初期化（既存テーブルがあればスキップ）
        init_db()

        # テキストのみDBに保存（embedding=NULL、ベクトル化は/srで遅延実行）
        counts: dict = {}
        inserted = save_chunks_text_only(chunks, counts=counts)

        # セッションIDは先頭チャンクから取得（短縮表示用）
        session_short = chunks[0].get("session_id", "")[:8]
        _log(f"{inserted}件のメモリを保存、{counts.get('extended', 0)}件の返答を更新しました"
             f"（セッション: {session_short}）")

    except json.JSONDecodeError as e:
        # stdinのJSONパースに失敗した場合
        _log(f"エラー: JSONのパースに失敗しました: {e}")

    except Exception as e:
        # その他の予期しないエラー（Claude Codeの動作は止めない）
        _log(f"エラー: {e}")


if __name__ == "__main__":
    main()
