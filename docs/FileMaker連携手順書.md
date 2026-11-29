# FileMaker連携手順書（第3段階）

## 連携情報を用意する

FileMakerのボタンから、ログイン中の職員を識別する使い捨ての署名付きURLを開きます。院内AI基盤はFileMakerから渡された部署コードをログインのたびに使い、部署名は院内AI基盤の部署マスタから表示します。

| 項目 | FileMakerで用意する値 |
|---|---|
| 利用者ID | `Get ( AccountName )` または、それにひも付く固定の職員ID |
| 氏名 | 職員マスタの表示用氏名 |
| 所属部署 | 現在の部署コードのJSON配列。兼務は複数、未所属は `[]` |
| 権限 | 院内AI基盤の管理者として許可した職員のみ `admin`。その他は `user` |
| 移動先 | 空欄はポータル。`note` は院内資料AIノート |

まず検証用ファイルで架空の職員を使います。一般職員が編集できるレイアウトの入力欄やボタンのパラメータに、ID・部署・権限を任せないでください。ボタンのパラメータは移動先だけに使います。

## 共有鍵を作る

Windowsのリポジトリで、乱数32バイトの鍵を生成します。macOSでは先頭を `.venv/bin/python` に置き換えます。

```powershell
.\.venv\Scripts\python.exe -m tools.make_token --generate-key
```

出力した16進数を、院内AI基盤のデータ管理担当者とFileMakerの管理担当者が、院内の承認済みの機密情報共有手段で設定します。`config.toml` の `[filemaker.keys]` に `k1 = "<64文字の16進数>"` を追加してアプリを再起動します。環境変数 `HOSPITAL_AI_FM_KEYS_JSON` を使う場合は `{"k1":"<64文字の16進数>"}` 形式で設定します。環境変数がある場合は鍵一覧に優先します。`config.toml` はGitの対象外です。

FileMakerでは設定テーブルの保護対象フィールドへ同じ16進数を設定します。一般職員の権限セットからフィールドの参照・更新を禁止し、スクリプトの編集も管理者に限定します。鍵の取得だけを権限付きサブスクリプトにする場合は、一般職員が鍵を返す処理を直接実行できないようにします。鍵を受け取って署名する処理を同じ権限付きスクリプト内に置くと、開くURLだけを使って連携を確認できます。

鍵の更新では、サーバー側に `k2` を追加して起動し直し、次にFileMakerの設定で鍵IDと鍵を `k2` に変更します。全ボタンで新鍵のログインを確認し、旧トークンの有効時間が過ぎてから `k1` を削除します。

## 起動スクリプトの例

実際のファイルに合わせて `職員::表示名`、`職員::部署コードJSON`、`職員::院内AI管理者` と、保護された `連携設定` の項目名を置き換えます。`職員` の参照先は `Get ( AccountName )` に一致する本人のレコードに固定してください。氏名と権限を取得できなかった場合は、スクリプトを終了します。FileMakerとサーバーの時計を同期します。

```text
変数を設定 [ $uid ; 値: Get ( AccountName ) ]
変数を設定 [ $name ; 値: 職員::表示名 ]
変数を設定 [ $depts ; 値: If ( IsEmpty ( 職員::部署コードJSON ) ; "[]" ; 職員::部署コードJSON ) ]
変数を設定 [ $role ; 値: If ( 職員::院内AI管理者 = 1 ; "admin" ; "user" ) ]
変数を設定 [ $kid ; 値: 連携設定::鍵ID ]
変数を設定 [ $keyHex ; 値: 連携設定::鍵16進 ]
変数を設定 [ $dest ; 値: Get ( ScriptParameter ) ]
If [ IsEmpty ( $uid ) or IsEmpty ( $name ) or IsEmpty ( $kid ) or Length ( $keyHex ) < 64 or ( not IsEmpty ( $dest ) and $dest ≠ "note" ) ]
  現在のスクリプト終了
End If
変数を設定 [ $seconds ; 値: Int ( Get ( CurrentTimeUTCMilliseconds ) / 1000 ) - 62135596800 ]
変数を設定 [ $json ; 値: JSONSetElement ( "{}" ;
  [ "v" ; 1 ; JSONNumber ] ; [ "kid" ; $kid ; JSONString ] ;
  [ "uid" ; $uid ; JSONString ] ; [ "name" ; $name ; JSONString ] ;
  [ "depts" ; $depts ; JSONArray ] ; [ "role" ; $role ; JSONString ] ;
  [ "iat" ; $seconds ; JSONNumber ] ; [ "nonce" ; Get ( UUID ) ; JSONString ] ) ]
If [ not IsEmpty ( $dest ) ]
  変数を設定 [ $json ; 値: JSONSetElement ( $json ; "dest" ; $dest ; JSONString ) ]
End If
変数を設定 [ $payload ; 値: Substitute ( Base64EncodeRFC ( 4648 ; $json ) ;
  [ "+" ; "-" ] ; [ "/" ; "_" ] ; [ "=" ; "" ] ; [ Char ( 13 ) ; "" ] ; [ Char ( 10 ) ; "" ] ) ]
変数を設定 [ $rawSignature ; 値: CryptAuthCode ( $payload ; "SHA256" ; HexDecode ( $keyHex ; "fm-key.bin" ) ) ]
変数を設定 [ $signature ; 値: Substitute ( Base64EncodeRFC ( 4648 ; $rawSignature ) ;
  [ "+" ; "-" ] ; [ "/" ; "_" ] ; [ "=" ; "" ] ; [ Char ( 13 ) ; "" ] ; [ Char ( 10 ) ; "" ] ) ]
URL を開く [ ダイアログなし ; "https://<院内サーバー名>/auth/fm?token=" & $payload & "." & $signature ]
```

鍵欄には16進文字列が入っています。署名時に `HexDecode` でバイト列へ戻すと、Python側と同じ鍵を使えます。署名の対象はBase64URLにした `$payload` です。FileMakerの関数名は Claris のリファレンスで確認できます。[CryptAuthCode](https://help.claris.com/ja/pro-help/content/cryptauthcode.html) [Base64EncodeRFC](https://help.claris.com/en/pro-help/content/base64encoderfc.html) [JSONSetElement](https://help.claris.com/en/pro-help/content/jsonsetelement.html) [UTCミリ秒](https://help.claris.com/en/pro-help/content/get-currenttimeutcmilliseconds.html)

FileMakerのボタン設定でこのスクリプトを選び、「院内AI基盤」のボタンはスクリプト引数を空欄、「院内資料AIノート」のボタンは `"note"` にします。検証時、FileMakerとアプリが同じPCにあり、アプリが開発モードの場合は起動先を `http://127.0.0.1:8000` にできます。

## 動作確認

Pythonのテスト用トークンで、FileMakerファイルの編集前に確認できます。アプリと同じ設定を読み込むフォルダで次を実行し、表示されたURLを60秒以内に開きます。`--department` は兼務部署の数だけ指定できます。検証画面に貼り付けるときは `--token-only` を付けます。

```powershell
.\.venv\Scripts\python.exe -m tools.make_token --kid k1 --department D010 --department D025 --dest note
```

1. 開発モードの「トークン検証テスト」で、架空のトークンが成功することを確認します。この画面ではnonceを消費しません。
2. 起動URLを開き、氏名、兼務部署、移動先を確認します。再度同じURLを開くとログインできません。
3. 別のトークンの署名を1文字変えた場合、または発行から60秒を超えた場合にログインできないことを確認します。管理画面の監査ログで、画面に表示されなかった理由を確認します。
4. 検証用FileMakerファイルのボタンから同じ操作を試します。現在の確認はテスト用トークンまでなので、実際の職員マスタからの値と署名結果はこの手順で突き合わせます。

期限の既定は発行から60秒です。発行側の時計が先行している場合は30秒まで許容します。監査ログで使う接続元IPは、アプリが直接受けた接続から取得します。第5段階でHTTPSを設定するときは、リバースプロキシなどのアクセスログにも `/auth/fm` のクエリを記録しない設定にしてください。
