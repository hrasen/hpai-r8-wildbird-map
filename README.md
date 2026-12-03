# 令和8(2026)年シーズン 高病原性鳥インフルエンザ 野鳥発生マップ

環境省が公表する国内の野鳥における高病原性鳥インフルエンザ発生状況（令和8(2026)年シーズン）を定期取得し、地図（Leaflet + 国土地理院タイル）付き単一HTML（`index.html`）として自動更新・公開するリポジトリです。  
仕組み・見た目は家きん版 [`hrasen/hpai-r8-map`](https://github.com/hrasen/hpai-r8-map) をベースにしています。

## データ源

- **環境省「高病原性鳥インフルエンザに関する情報」**  
  https://www.env.go.jp/nature/dobutsu/bird_flu/
- **発生状況PDF**（上記ページ内の「令和8(2026)年シーズンの野鳥における鳥インフルエンザ発生状況」PDFリンクを自動取得）  
  例（令和8年12月2日現在）: https://www.env.go.jp/content/000438579.pdf
- **市町村代表座標**  
  `municipalities_coords.csv`（`generate_coords_csv.py` により Code for FUKUI の全国自治体オープンデータから生成）

※ 陽性確定事例（PDF内の「○例目」）のみを抽出対象としています（陰性事例「－」および「疑い事例」は除外）。

## 更新間隔・自動更新・異常時の保護

- `.github/workflows/update-hpai.yml` により、**毎時15分（JST / `cron: "15 * * * *"`）** および手動実行（`workflow_dispatch`）で `python hpai_monitor.py` を実行します。依存関係はワークフロー・ローカルともに `pip install -r requirements.txt` に統一しています。
- 取得したPDFのURLおよびSHA-256ハッシュを `hpai_state.json` と比較し、かつ既存の `index.html`・`hpai_r8_wildbird_data.json`・`hpai_state.json` がすべて有効な場合のみ「変動なし」として終了します。
- 既存の出力ファイルが欠落または破損している場合は、PDFに変化がなくても自動的に再生成します。
- 書き込み前に、PDFからの表・必須列の検出、0件拒否、事例番号の一意性・連続性（1〜Nの連番）、既存の件数・最大事例番号からの予期しない減少、および `map_template.html` の有効性を検証します。リンク不明・検証失敗・テンプレート不備の場合は、既存の3ファイル（`index.html` / `hpai_r8_wildbird_data.json` / `hpai_state.json`）を変更せず保持し、0以外の終了コードで異常終了します。
- 検証を通過した場合のみ全出力を一時ファイルへ生成・検証したうえで置換し、状態ファイル（`hpai_state.json`）を最後に更新します。
- 変更があった場合はリポジトリへ自動コミット・プッシュしたうえで、`actions/upload-pages-artifact` と `actions/deploy-pages` により GitHub Pages へ明示的にデプロイします。

## GitHub Pages の公開設定と手順

`GITHUB_TOKEN` による `git push` では「ブランチを公開元にした GitHub Pages」の再ビルドが起動されないため、本リポジトリのワークフローは **GitHub Actions からの明示デプロイ**（`actions/configure-pages`・`actions/upload-pages-artifact`・`actions/deploy-pages`）を採用しています。

1. GitHub 上の対象リポジトリで **Settings** → **Pages** を開く。
2. **Build and deployment** の **Source** を **GitHub Actions** に変更する。
3. **Actions** タブから **Update HPAI Wildbird Map** を選択し、**Run workflow** を実行して初回公開する（以降は毎時15分の定期実行で更新があった際に自動デプロイされます）。

## 元リポジトリ（家きん版 `hrasen/hpai-r8-map`）との違い

| 項目 | 家きん版 (`hrasen/hpai-r8-map`) | 野鳥版 (本リポジトリ) |
|---|---|---|
| データ源 | 農林水産省ページ・進捗PDF・都道府県公表ページ | 環境省ページ・野鳥発生状況PDF |
| 対象事例 | 家きん発生農場・関連施設 | 野鳥の陽性確定事例（○例目） |
| 主な表示項目 | 殺処分対象羽数、殺処分実績・進捗率、開始/完了日時、農水省/県公表リンク | 回収・採取日、確定日、検体の種類、鳥種、国内希少野生動植物種、陽性数、簡易検査、HA亜型、最終判定、野鳥監視重点区域（指定日・解除日）、環境省リンク |
| ステータス分類 | 殺処分中 / 殺処分完了 | 監視区域指定中 / 解除済 |
| 出力JSONファイル | `hpai_r8_data.json` | `hpai_r8_wildbird_data.json` |
| 通知機能 | Gmail通知・Windowsデスクトップ通知あり | **無効**（ワークフローから `HPAI_GMAIL_*` シークレット参照を削除） |
| Google Drive出力 | `GDRIVE_HTML_PATH` へ同期コピー | **無効**（`GDRIVE_HTML_PATH = ""` 固定でローカル実行時も書き込まない） |
| GitHub Pages公開 | ブランチへの push のみ | commit/push に加え `actions/deploy-pages` で明示デプロイ |

## 確かめられなかった値・留意事項

公表資料から直接確認できない値は推測で補完せず、以下の通り扱っています。

- **鳥種（`species`）**: 環境試料（水）や一部の野鳥糞便など、環境省PDFの「種名」欄が「ー」（未記載）の事例は `"不明"` としています。
- **簡易検査（`rapid_test_result`）**: PDF上で「ー」の事例は `"未実施・記載なし"` としています。
- **亜型・最終判定（`final_result` / `subtype`）**: 最終判定が `"検査中"` の事例は `"H5亜型（最終判定検査中）"`、NA亜型が確定できない事例は `"H5亜型（NA亜型確定不可）"` のように公表値の範囲で記載しています。
- **個別報道発表URL（`moe_press_url`）**: 環境省トップページの報道発表一覧に掲載されている事例（例：野鳥国内1例目・2例目）のみ個別リンクを付与し、掲載がない事例は空として発生状況PDFへのリンクを表示しています。
- **緯度・経度（`lat` / `lng`）**: 回収・採取地点の正確な座標は公表されていないため、`municipalities_coords.csv` の市町村代表点を使用しています。同一市町村で複数事例がある場合は視認性のため円状に微小オフセットしています。

## ローカル実行方法

```bash
pip install -r requirements.txt
python hpai_monitor.py
```

- `--force`: PDFに変更がなくても強制的に再解析・再生成します（表構造・番号連続性・減少チェックは引き続き実行されます）。
- `--allow-decrease`: 環境省の公表訂正等で事例数・最大事例番号が前回より減少した場合に、意図的な更新を許可します。
- `--debug`: PDFのヘッダー列検出結果と抽出行をログに出力します。
