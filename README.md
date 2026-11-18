# PixAI一括ダウンローダー

MuMuで広告視聴・ポイント消費・画像生成を行い、生成済み画像の取得だけをPC側で自動化する小さなツールです。MuMuの画面操作やADBは使いません。

PixAIのWeb版に専用ブラウザプロファイルで一度ログインすると、以後はそのセッションから生成履歴を取得します。ログインにはインストール済みの通常版Chromeを使います。現行のREST履歴API `/v2/user/me/tasks` から `outputs.mediaIds` と元プロンプトを取得し、未処理画像だけを並列ダウンロードします。旧形式の `outputs.batch` も読み取れます。処理済み画像はタスクIDごとの圧縮マスクとして `.pixai-state.json` に保存し、ローカルから削除した画像も再取得しません。

元プロンプトはファイル名に入れず、画像本体のXMPメタデータへ埋め込みます。現在のWebP、PNG、JPEGに対応し、画像の再エンコードは行いません。XMP非対応形式の場合だけ、`画像名.ext.prompt.txt` をフォールバックとして作成します。メタデータの確認にはExifToolなどが使えます。ファイル名は既存ファイルに合わせて `from-PixAI-{task_id}-{番号}.{拡張子}` になります。番号は0始まりです。

## 初回セットアップ

PowerShellでプロジェクトフォルダを開き、次を実行します。

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Playwrightがすでに入っている環境では、`python -m pip install -r requirements.txt` だけで動かせます。通常版Google Chromeも必要です。

## 使い方

最初に、ダウンローダー専用のブラウザプロファイルへPixAIログインを1回だけ行います。

```powershell
python pixai_downloader.py --login
```

初回だけ開いた通常版ChromeでPixAIにログインし、ログイン完了後にターミナルでEnterを押してください。パスワードやBearerトークンはこのプロジェクトの設定ファイルやログには保存しません。ブラウザのセッションは `.pixai-chrome-profile` に保持されます。以後の定期実行でChromeが閉じている場合は、通常版Chromeのヘッドレスモードで裏側だけ起動します。

まず現在の履歴を一括取得する場合:

```powershell
python pixai_downloader.py --once --workers 8
```

日本時間の本日作成分だけを1回取得する場合:

```powershell
python pixai_downloader.py --once --today --workers 8
```

`--today` はタスクの `createdAt` を日本時間へ変換して判定します。既に保存済みの画像は再取得しません。

8月7日以前（8月7日を含む）の手動取得分を対象外にして、8月8日以降の生成だけを1回取得する場合:

```powershell
python pixai_downloader.py --once --after-date 2026-08-07 --workers 8
```

以後の生成を自動監視する場合:

```powershell
python pixai_downloader.py --watch --interval 20 --workers 8 --log-file pixai-downloader.log
```

画面を出さずに起動する場合は、次でも実行できます。

```powershell
.\start_watch.ps1
```

この起動補助は、`.venv` があればそのPythonを使い、なければPATH上のPythonを使います。Windowsのタスクスケジューラから `powershell.exe -ExecutionPolicy Bypass -File C:\path\to\pixai\start_watch.ps1` をログオン時に起動する設定にすると、常駐監視にできます。

## 定期実行（8月8日以降のみ）

専用プロファイルへ一度ログインした後、10分間隔で未取得画像だけを取得するタスクを登録できます。タスクは現在のWindowsユーザーとして実行し、同時起動は抑止します。ターミナルは表示しません。1回の実行は既定で60分を上限とし、通信やブラウザが固まっても専用プロセスを終了して次の周期へ戻します。

```powershell
python pixai_downloader.py --login
```

ログイン完了後にEnterを押して終了したら、次を実行します。

```powershell
.\install_task.ps1
```

間隔を変える場合は、例えば30分間隔です。

```powershell
.\install_task.ps1 -IntervalMinutes 30
```

1回の実行上限を変更する場合は、例えば2時間です。

```powershell
.\install_task.ps1 -MaxRuntimeMinutes 120
```

停止・登録解除:

```powershell
.\uninstall_task.ps1
```

対象日を変える場合は `-MinimumCreatedDate YYYY-MM-DD` を指定します。`2026-08-07` の場合、日本時間2026年8月8日以降だけが対象です。

フルスクリーンのゲームなどが前面にある場合は、その周期の処理を自動で延期します。ゲーム終了後の次の周期で再実行されるため、ゲーム中にChromeを起動して画面を奪うことを避けられます。延期の記録は `pixai-downloader.log` に残ります。

履歴は30件ずつページ送りし、初回は対象日まで全件を照合して停止中の未取得分も回収します。以後は前回の成功日から1日重ねて最近の履歴を確認し、24時間ごとに対象期間全体を再照合します。古いタスクが遅れて完成した場合もこの再照合で回収します。同期時刻は履歴取得・画像保存がすべて成功してから更新します。失敗した画像は次の周期で再試行します。

取得済み判定は圧縮マスクを直接参照します。未登録画像と既存ファイルを照合する場合もフォルダを1回だけ走査するため、画像が増えても画像ごとのフォルダ検索は行いません。

認証は履歴画面を開く操作に依存せず、現行のCookie方式と従来のAuthorizationヘッダー方式の両方に対応します。Cookie方式はユーザー情報APIの認証成功で確認し、履歴取得にはブラウザのCookieをそのまま使用します。並列画像保存にも同じセッションのCookieをメモリ内だけで引き継ぎ、ドメイン・パス・HTTPSの制約を維持します。認証情報をログや取得済み記録には保存しません。通信待ちは1リクエスト30秒で打ち切り、一時的な通信障害やHTTP 429・5xxは最大3回まで再試行します。HTTP 401はセッションの再取得を1回試し、それでも失敗した場合に再ログインが必要と記録します。応答形式の変更やHTTP 403は、ログイン切れとは区別して記録します。

保存先は既定で `E:\\chromedownload\\pixai` です。変更する場合は `--output D:\\PixAI\\images` を指定します。初回起動時に過去履歴をダウンロードしたくない場合は、次のようにします。

```powershell
python pixai_downloader.py --watch --from-now
```

監視を止めるときはCtrl+Cです。`--watch` のプロセスをWindowsのタスクスケジューラでログオン時に起動すれば、MuMuを使っている間ずっと裏で監視できます。

## 注意点

- PixAIのWebアプリが使う履歴APIを利用するため、PixAI側の仕様変更で修正が必要になる可能性があります。
- 生成直後にタスクがまだ完了していない場合は、次の監視周期で再確認します。
- `--once` または例外終了時は、その実行で起動した専用ヘッドレスChromeだけをプロセスツリーごと終了します。既存CDPへ接続した場合や、`--login` の画面表示Chromeは終了しません。
- 定期タスクは1回の実行が既定の60分を超えると、その実行で起動したPythonと専用ヘッドレスChromeだけを終了します。通常版Chromeや他のアプリは終了しません。タスクスケジューラ側にも同じ上限を設定します。
- 既定の同時数は8です。429や通信エラーが出る場合は `--workers 4` に下げてください。
- 保存先の正規ファイル名を起動時に走査し、`task_id` と画像番号を処理済みとして登録します。画像をローカルから削除しても、意図的な削除とみなして再ダウンロードしません。
- 再取得したい場合は、該当タスクの処理済み記録を状態ファイルから除外する必要があります。全履歴を作り直す場合は、バックアップ後に `.pixai-state.json` を削除して再実行してください。
- `.pixai-chrome-profile` はログインセッションを含むため、共有・Git登録しないでください。

## テスト

```powershell
python -m unittest discover -s tests -v
```
