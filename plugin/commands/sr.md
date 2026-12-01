未処理の会話を今すぐベクトル化します。

会話のDB保存は毎ターンのStopフックが済ませている。このコマンドは保存をしない。
未ベクトル化の分も、キーワード検索には最初から当たる。

## 重要: 非ブロッキング実行（必須）

POST は **必ず `run_in_background: true` で実行**すること。
投げたら即「バックグラウンドで処理中」とユーザーに伝え、**会話を続行**する。
完了通知が来たらレスポンスを読んで結果を報告する。2回投げるな。

## 実行フロー（常駐 + アイドルタイムアウト daemon）

モデル（ruri-v3-310m・約1.2GB）のコールドロードは ~9秒かかる。daemon を一度起動したら10分だけ居座らせ、無操作が10分続けば自動 exit する。
health check の途中経過を垂れ流すな。「spawn → 待機ループ → POST」の一本道で処理する（重複 spawn はポート bind に失敗して無害に終わる）。

### Step 1: daemon を hidden で spawn（PowerShell）

```powershell
& "/path/to/claude-vector-LTM/scripts/spawn_daemon.ps1"
```

### Step 2: 起動完了を待機 → POST /embed_pending（bash・バックグラウンド）

```bash
bash "/path/to/claude-vector-LTM/scripts/sr_post.sh"
```

## レスポンスと報告

```json
{"embedded":3}
```

「ベクトル化: N 件」と端的に伝える。0件なら「未処理なし」。エラーはそのまま報告。
1回の POST で処理するのは最大100件。100件ちょうどが返ったら、残りがあるので同じ Step 2 をもう一度撃ってよい。
