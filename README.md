# claude-vector-LTM

Claude Code にセッションをまたいだ長期記憶を持たせるツールです。
名前の LTM は long-term memory（長期記憶）の略です。
旧名は sui-memory で、データの保存先（`~/.sui-memory`）と内部の名前には旧名が残っています。

A long-term memory for Claude Code that persists across sessions.
LTM stands for long-term memory.
The tool was formerly named sui-memory; the data directory (`~/.sui-memory`) and internal names still use the old name.

[日本語](#日本語) | [English](#english)

---

## 日本語

### 何をするツールか

Claude Code は、新しいセッションを始めると、前のセッションの会話を覚えていません。
claude-vector-LTM は、会話を発言と返答の組に分けて手元の SQLite に保存し、あとから検索できるようにします。
保存した会話を Claude の文脈に差し込む役は、姉妹ツールの [kizami](https://github.com/sakuranjunkie-staff/kizami) が担います。

会話の保存にも検索にも、外部のサービスや LLM は使いません。
ベクトル化のモデル（[Ruri v3-310m](https://huggingface.co/cl-nagoya/ruri-v3-310m)）だけは、初回に Hugging Face からダウンロードします。

### 保存とベクトル化を分ける理由

ベクトル化には、約 1.2GB のモデルを読み込む必要があります。
返答のたびに読み込むと時間がかかるので、保存とベクトル化を分けています。

**保存**は、返答が終わるたびに Stop フックが行います。
書き込むのはテキストだけで、モデルは読み込みません。
キーワード検索の索引も同時に更新されるため、保存した会話はすぐにキーワードで探せます。

**ベクトル化**は、未処理の組をまとめて後から行います。
担当するのは、モデルを読み込んだまま待機する常駐プロセス（daemon）です。
ベクトル化が済むと、言葉が一致しなくても意味の近い会話を探せるようになります。

ベクトル化は、次の三つのきっかけで走ります。

| きっかけ | 動かすもの |
|---|---|
| `/sr` を打つ | このリポジトリ |
| 未処理の組が 30 件以上ある状態で発言する（daemon の起動中のみ） | kizami |
| 会話が 30 分止まり、巡回が記録用のコマンド `/sl` を自動で実行する | kizami |

`/sl` は会話の要点を記録する自作のコマンドで、このリポジトリには含まれていません。
手で打つ `/sl` のように、自作のコマンドの最後にベクトル化を足す手順は、「`/sr`」の節にあります。

### 保存する組の単位

一組は、一つの発言と、次の発言までに Claude が書いた返答の全部です。

- **作業中に打った発言**：Claude が道具を使っている間に打った発言も、新しい組を始めます。
- **返答の前に足した発言**：返答が一文も無いうちに次の発言を打つと、前の発言とつないで一組にします。
- **書き直した発言**：送った発言を取り消して書き直すと、書き直した方だけを保存します。ただし、返答を中断してから書き直した発言は足した発言と見分けられず、両方がつながって残ります。
- **裏で動いた処理の通知**：発言とはみなしません。通知の後に書かれた返答は、元の発言の組に足します。

次のものは保存しません。

- 3 文字に満たない発言と、その返答
- 引数の無いスキルのコマンド（`/sl` など）と、その実行の報告
- Claude Code が自動で作る要約と、スキルの本文
- 会話の枝分かれでできた写し（時刻と発言が元の組と同じもの）

### 鍵の伏せ字

保存の前に、形から鍵と分かる文字列を `[伏せ字]` に置き換えます。

- **鍵そのものの形**：Anthropic、OpenAI、Stripe、GitHub、AWS、Google、Slack、Hugging Face、npm、xAI、SendGrid の鍵と、JWT、秘密鍵のブロック
- **項目名の後ろの値**：接続文字列のパスワード、`Authorization: Bearer` の値、`SECRET`、`TOKEN`、`PASSWORD`、`API_KEY` を名前に含む大文字の環境変数の値、日本語で書いたパスワードと暗証番号（数字を含むもの）

JSON や YAML に書いたパスワード、小文字の変数名、`DB_PASS` のような略した名前は対象にしていません。
普通の文を壊さないよう、形がはっきりしたものに絞っているためです。
会話に書いた秘密の情報は、伏せ字にならずに残りうるものとして扱ってください。

### 検索の仕組み

検索では、キーワード検索とベクトル検索の結果を一つの順位にまとめます。

- **キーワード検索**：SQLite の FTS5（trigram）を使います。質問文から英数字、カタカナ、漢字の 3 文字以上の連なりを取り出し、どれかを含む会話を探します。
- **ベクトル検索**：Ruri v3-310m と [sqlite-vec](https://github.com/asg017/sqlite-vec) を使い、コサイン距離の近い順に並べます。ベクトル化の対象は、各組の先頭 2,000 字です。返答が長くて入り切らない組では、返答の残りを区切り、区切りごとにもう一つずつベクトルを持ちます。
- **順位の統合**：RRF（Reciprocal Rank Fusion）で、二つの検索の順位を点数に直して足します。
- **時間減衰**：古い会話ほど点数を下げます。既定の半減期は 180 日です。

ベクトル化がまだの組には、キーワード検索だけが当たります。

### 必要な環境

- Python 3.12 以上
- [uv](https://github.com/astral-sh/uv)
- Claude Code

動作を確かめているのは Windows だけです。
daemon を起動するスクリプトは PowerShell で書かれています。

### インストール

```bash
git clone https://github.com/sakuranjunkie-staff/claude-vector-LTM.git
cd claude-vector-LTM
uv sync
```

### Stop フックの設定

`~/.claude/settings.json` に、次の設定を足します。
`/path/to/claude-vector-LTM` は、clone した場所に書き換えてください。
`async` を `true` にすると、保存の終わりを待たずに次の操作へ移れます。

```json
{
  "hooks": {
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "uv run --project /path/to/claude-vector-LTM python /path/to/claude-vector-LTM/src/hook.py",
            "async": true
          }
        ]
      }
    ]
  }
}
```

### `/sr`：溜まった会話を今すぐベクトル化する

`/sr` は、まだベクトル化されていない組をまとめてベクトル化します。
保存は行いません。
保存は、返答が終わるたびに Stop フックが済ませているためです。

設定の手順は次のとおりです。

1. `plugin/commands/sr.md` を `~/.claude/commands/sr.md` にコピーする。
2. コピーしたファイルの `/path/to/claude-vector-LTM` を、clone した場所に書き換える。

`/sr` は、daemon を起動してから、裏で `/embed_pending` を呼びます。
モデルの読み込みに約 9 秒かかりますが、その間も会話は続けられます。
起動した daemon は、要求が 10 分間なければ自分で終了します。
一回に処理するのは 100 件までです。

自作のコマンドの最後にベクトル化を足すには、そのコマンドの手順に次の二つを書きます。
二つ目はバックグラウンドで実行させてください。

```powershell
& "/path/to/claude-vector-LTM/scripts/spawn_daemon.ps1"
```

```bash
bash "/path/to/claude-vector-LTM/scripts/sr_post.sh"
```

### daemon の API

daemon は、既定では `127.0.0.1` の 7766 番ポートで待ち受けます。
ベクトル化の要求が重なると、順番を待って一つずつ処理します。
ポートは環境変数 `SUI_MEMORY_DAEMON_PORT` で変えられます。

| 要求 | 動作 |
|---|---|
| `GET /health` | 動作中かどうかを返す |
| `POST /embed_pending` | 未処理の組をベクトル化する（`batch_size` は 1〜1000、既定は 100） |
| `POST /search_recent` | 直近 7 日の会話を検索する（`limit` は 1〜200、既定は 5） |
| `POST /save_session` | 会話の記録ファイルを読み、テキストを保存する |
| `POST /save_and_embed` | 保存とベクトル化を続けて行う |

保存した会話をほかのサイトに読まれないよう、daemon は次の要求に 403 を返します。

- Host が `127.0.0.1` でも `localhost` でもない要求
- Origin ヘッダのある要求と、Sec-Fetch-Site が `none` 以外の要求
- `Content-Type: application/json` を宣言していない POST

### Python から検索する

```python
import sys
sys.path.insert(0, "/path/to/claude-vector-LTM/src")
from retriever import search, search_recent, search_by_timerange

# 全期間
search("Supabase 移行", limit=5)

# 直近 7 日
search_recent("認証の実装", limit=5)

# 133 日前から 103 日前まで
search_by_timerange("バグ修正", days=133, until_days=103, limit=5)

# キーワード検索だけで探す（モデルを読み込まない）
search_recent("認証の実装", use_vector=False)
```

結果の `score` は、並べ替えのための値です。
会話がどれだけ近いかは、`distance`（コサイン距離、小さいほど近い）で判断します。
キーワード検索だけで見つかった会話では、`distance` は `None` になります。

### データの保存先

会話は `~/.sui-memory/memory.db` に、暗号化せずに保存されます。

```sql
CREATE TABLE memories (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    project        TEXT,            -- 作業フォルダのパス
    project_name   TEXT,            -- 作業フォルダの名前
    user_text      TEXT NOT NULL,   -- ユーザーの発言
    assistant_text TEXT NOT NULL,   -- Claude の返答
    timestamp      TEXT NOT NULL,   -- 発言の時刻（ISO 8601）
    created_at     REAL NOT NULL,   -- 保存した時刻（Unix 時刻）
    embedding      BLOB             -- float32 の 768 次元。ベクトル化の前は NULL
);

-- 長い返答の続きのベクトル。piece = -1 は「区切る物が無い」という印
CREATE TABLE memory_vectors (
    memory_id INTEGER NOT NULL,
    piece     INTEGER NOT NULL,
    embedding BLOB,
    PRIMARY KEY (memory_id, piece)
) WITHOUT ROWID;
```

### kizami との分担

| ツール | 役割 |
|---|---|
| claude-vector-LTM | 会話の保存、ベクトル化、検索 |
| [kizami](https://github.com/sakuranjunkie-staff/kizami) | 時間の経過と、関連する会話（セッションに一度）の差し込み、巡回による自動の記録、`/recall` |

### 着想

設計の着想は、[noprogllama](https://zenn.dev/noprogllama) 氏の [Zenn の記事](https://zenn.dev/noprogllama/articles/7c24b2c2410213) から得ました。

### ライセンス

MIT

---

## English

### What it does

When you start a new session, Claude Code does not remember the previous one.
claude-vector-LTM splits each conversation into pairs of a prompt and its reply, stores them in a local SQLite database, and makes them searchable.
Injecting the stored conversations into Claude's context is the job of the companion tool, [kizami](https://github.com/sakuranjunkie-staff/kizami).

Neither saving nor searching uses an external service or an LLM.
The one download is the embedding model, [Ruri v3-310m](https://huggingface.co/cl-nagoya/ruri-v3-310m), fetched from Hugging Face on first use.

### Why saving and embedding are separate

Embedding requires loading a model of about 1.2 GB.
Loading it after every reply would be slow, so the two steps are split.

**Saving** is done by a Stop hook each time a reply finishes.
It writes text only and does not load the model.
The keyword index is updated in the same step, so a saved conversation can be found by keyword right away.

**Embedding** is done later, in batches, for the pairs that are still pending.
A background process (the daemon) that keeps the model loaded does the work.
Once a pair is embedded, it can be found by meaning even when no words match.

Embedding runs on any of these three triggers.

| Trigger | Run by |
|---|---|
| You type `/sr` | This repository |
| You send a prompt while 30 or more pairs are pending (only if the daemon is running) | kizami |
| A conversation has been idle for 30 minutes and the watcher runs the logging command `/sl` | kizami |

`/sl` is a custom command that writes a summary of the session, and it is not part of this repository.
The "`/sr`" section shows how to add embedding to the end of a command of your own, as the manual `/sl` does.

### What counts as a pair

A pair is one prompt and everything Claude writes until the next prompt.

- **Prompts typed while Claude is working**: a prompt typed while Claude is using tools starts a new pair.
- **Prompts added before a reply**: if you send another prompt before Claude has written any text, the two are joined into one pair.
- **Rewritten prompts**: if you take back a prompt and rewrite it, only the rewritten one is saved. A prompt rewritten after interrupting a reply cannot be told apart from an added one, so both are kept, joined together.
- **Notifications from background tasks**: these are not prompts. Text written after a notification is added to the pair of the original prompt.

The following are not saved:

- prompts shorter than three characters, and their replies
- skill commands without arguments, such as `/sl`, and the reports they produce
- the summaries Claude Code generates automatically, and the bodies of skills
- copies made by forking a session (pairs with the same time and prompt as the original)

### Masking of keys

Before saving, strings that can be recognized as keys by their form are replaced with `[伏せ字]` ("redacted").

- **Keys recognized by their own form**: keys of Anthropic, OpenAI, Stripe, GitHub, AWS, Google, Slack, Hugging Face, npm, xAI and SendGrid, JWTs, and private key blocks
- **Values after a name**: passwords in connection strings, the value of `Authorization: Bearer`, values of upper-case environment variables whose name contains `SECRET`, `TOKEN`, `PASSWORD` or `API_KEY`, and passwords and PINs written in Japanese (those containing a digit)

Passwords in JSON or YAML, lower-case variable names and shortened names such as `DB_PASS` are not covered.
Masking is limited to clear forms so that ordinary text is not damaged.
Treat any secret you typed in a conversation as possibly stored unmasked.

### How search works

A search merges keyword results and vector results into one ranking.

- **Keyword search**: uses SQLite FTS5 (trigram). It extracts runs of three or more alphanumeric, katakana or kanji characters from the query and finds conversations containing any of them.
- **Vector search**: uses Ruri v3-310m and [sqlite-vec](https://github.com/asg017/sqlite-vec), ordered by cosine distance. The first 2,000 characters of each pair are embedded. When a reply is too long to fit, the rest of it is split, and each piece gets a vector of its own.
- **Rank fusion**: converts the two rankings into scores with RRF (Reciprocal Rank Fusion) and adds them.
- **Time decay**: lowers the score of older conversations. The default half-life is 180 days.

Pairs that are not embedded yet are matched by keyword search only.

### Requirements

- Python 3.12 or later
- [uv](https://github.com/astral-sh/uv)
- Claude Code

Only Windows has been tested.
The script that starts the daemon is written in PowerShell.

### Installation

```bash
git clone https://github.com/sakuranjunkie-staff/claude-vector-LTM.git
cd claude-vector-LTM
uv sync
```

### Setting up the Stop hook

Add the following to `~/.claude/settings.json`.
Replace `/path/to/claude-vector-LTM` with the path of your clone.
With `async` set to `true`, you can continue without waiting for the save to finish.

```json
{
  "hooks": {
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "uv run --project /path/to/claude-vector-LTM python /path/to/claude-vector-LTM/src/hook.py",
            "async": true
          }
        ]
      }
    ]
  }
}
```

### `/sr`: embed pending conversations now

`/sr` embeds the pairs that have not been embedded yet.
It does not save anything.
The Stop hook has already saved every finished reply.

To set it up:

1. Copy `plugin/commands/sr.md` to `~/.claude/commands/sr.md`.
2. In the copied file, replace `/path/to/claude-vector-LTM` with the path of your clone.

`/sr` starts the daemon and then calls `/embed_pending` in the background.
Loading the model takes about 9 seconds, during which you can keep talking to Claude.
A daemon started this way exits by itself after 10 minutes without a request.
One call processes up to 100 pairs.

To add embedding to the end of a command of your own, put these two steps in its instructions.
Have the second one run in the background.

```powershell
& "/path/to/claude-vector-LTM/scripts/spawn_daemon.ps1"
```

```bash
bash "/path/to/claude-vector-LTM/scripts/sr_post.sh"
```

### Daemon API

By default, the daemon listens on port 7766 of `127.0.0.1`.
Overlapping embedding requests wait their turn and run one at a time.
The environment variable `SUI_MEMORY_DAEMON_PORT` changes the port.

| Request | Action |
|---|---|
| `GET /health` | Reports whether the daemon is running |
| `POST /embed_pending` | Embeds the pending pairs (`batch_size` 1 to 1000, default 100) |
| `POST /search_recent` | Searches conversations from the last 7 days (`limit` 1 to 200, default 5) |
| `POST /save_session` | Reads a transcript file and saves its text |
| `POST /save_and_embed` | Saves, then embeds |

To keep other sites from reading your saved conversations, the daemon answers 403 to:

- requests whose Host is neither `127.0.0.1` nor `localhost`
- requests with an Origin header, or with Sec-Fetch-Site set to anything other than `none`
- POST requests that do not declare `Content-Type: application/json`

### Searching from Python

```python
import sys
sys.path.insert(0, "/path/to/claude-vector-LTM/src")
from retriever import search, search_recent, search_by_timerange

# All time
search("Supabase migration", limit=5)

# Last 7 days
search_recent("auth implementation", limit=5)

# From 133 days ago to 103 days ago
search_by_timerange("bug fix", days=133, until_days=103, limit=5)

# Keyword search only (does not load the model)
search_recent("auth implementation", use_vector=False)
```

The `score` of a result is for ordering only.
To judge how close a conversation is, use `distance` (cosine distance; smaller is closer).
For conversations found by keyword search alone, `distance` is `None`.

### Where the data is stored

Conversations are stored unencrypted in `~/.sui-memory/memory.db`.

```sql
CREATE TABLE memories (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    project        TEXT,            -- path of the working directory
    project_name   TEXT,            -- name of the working directory
    user_text      TEXT NOT NULL,   -- the prompt
    assistant_text TEXT NOT NULL,   -- Claude's reply
    timestamp      TEXT NOT NULL,   -- time of the prompt (ISO 8601)
    created_at     REAL NOT NULL,   -- time it was saved (Unix time)
    embedding      BLOB             -- 768 float32 values; NULL until embedded
);

-- Vectors of the rest of long replies. piece = -1 marks a pair with nothing to split
CREATE TABLE memory_vectors (
    memory_id INTEGER NOT NULL,
    piece     INTEGER NOT NULL,
    embedding BLOB,
    PRIMARY KEY (memory_id, piece)
) WITHOUT ROWID;
```

### Division of work with kizami

| Tool | Role |
|---|---|
| claude-vector-LTM | Saving, embedding and searching conversations |
| [kizami](https://github.com/sakuranjunkie-staff/kizami) | Injecting elapsed time and, once per session, related conversations; automatic logging by the watcher, `/recall` |

### Inspiration

The design was inspired by [an article on Zenn](https://zenn.dev/noprogllama/articles/7c24b2c2410213) by [noprogllama](https://zenn.dev/noprogllama).

### License

MIT
