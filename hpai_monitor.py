import argparse
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import unicodedata
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from urllib.parse import urljoin

import pdfplumber
import requests
from bs4 import BeautifulSoup

# ==========================================
# 基本設定
# ==========================================
BASE_URL = "https://www.env.go.jp/nature/dobutsu/bird_flu/"
STATE_FILE = "hpai_state.json"
OUTPUT_JSON = "hpai_r8_wildbird_data.json"
COORDS_CSV = "municipalities_coords.csv"
TEMPLATE_HTML = "map_template.html"
OUTPUT_HTML = "index.html"
# Google Drive同期フォルダへの出力は無効（家きん版の上書き防止のため空文字固定）
GDRIVE_HTML_PATH = ""
LOG_FILE = "hpai_monitor.log"
LOG_BACKUP_DAYS = 30
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; HPAI-Wildbird-Monitor/1.0)"}
DASH_CHARS = {"ー", "―", "—", "−", "-", "─", "ｰ"}

# 通知はオーナー指示により無効化
ENABLE_DESKTOP_NOTIFY = False
ENABLE_GMAIL_NOTIFY = False

# 環境省PDFで使われるCJK部首補助文字（NFKCで常用漢字にならないもの）の補正表
CJK_RADICAL_TRANSLATION = str.maketrans(
    {
        "\u2ed8": "青",  # ⻘ -> 青
        "\u2ef2": "亀",  # ⻲ -> 亀
        "\u2ef3": "亀",  # ⻳ -> 亀
        "\u2eeb": "斉",  # ⻫ -> 斉
        "\u2eed": "歯",  # ⻭ -> 歯
        "\u2eef": "竜",  # ⻯ -> 竜
        "\u2ee9": "黄",  # ⻩ -> 黄
        "\u2ee8": "麦",  # ⻨ -> 麦
        "\u2ee4": "鬼",  # ⻤ -> 鬼
        "\u2ed4": "長",  # ⻔ (fallback unused)
        "\u2ed1": "長",  # ⻑ -> 長
    }
)


# ==========================================
# ロガー初期化（日付自動ローテーション）
# ==========================================
def setup_logger() -> logging.Logger:
    logger = logging.getLogger("hpai_monitor")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = TimedRotatingFileHandler(
        filename=LOG_FILE,
        when="midnight",
        interval=1,
        backupCount=LOG_BACKUP_DAYS,
        encoding="utf-8",
    )
    file_handler.suffix = "%Y-%m-%d"
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    return logger


logger = setup_logger()


# ==========================================
# テキスト正規化・数値抽出ユーティリティ
# ==========================================
def normalize_text(text: str | None) -> str:
    """全角英数・部首文字・スペース・改行を正規化して整形する"""
    if not text:
        return ""
    text = text.translate(CJK_RADICAL_TRANSLATION)
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip()


def is_empty_or_dash(value: str) -> bool:
    return not value or value in DASH_CHARS


def parse_positive_count(text: str) -> int | None:
    """『2』『6検体 (うち1検体で検出)』などから陽性数（個体数または陽性検体数）を抽出する"""
    if not text or is_empty_or_dash(text):
        return None
    cleaned = normalize_text(text).replace(",", "")
    # 「(うちN検体で検出)」形式
    m_det = re.search(r"うち\s*(\d+)\s*検体\s*で?\s*検出", cleaned)
    if m_det:
        return int(m_det.group(1))
    # 単独の数値（個体数）
    m_int = re.fullmatch(r"\d+", cleaned)
    if m_int:
        return int(cleaned)
    m_num = re.search(r"(\d+)\s*(?:羽|個体|検体)", cleaned)
    if m_num:
        return int(m_num.group(1))
    return None


def extract_subtype(ha_subtype: str, final_result: str) -> str:
    """最終判定・HA亜型から表示用の亜型文字列を組み立てる"""
    if final_result and not is_empty_or_dash(final_result) and final_result != "検査中":
        m = re.search(r"(H\d+N\d+亜型)", final_result)
        if m:
            return m.group(1)
        if "NA亜型確定不可" in final_result:
            return f"{ha_subtype or 'H5亜型'}（NA亜型確定不可）"
        return final_result
    if ha_subtype and not is_empty_or_dash(ha_subtype):
        if final_result == "検査中":
            return f"{ha_subtype}（最終判定検査中）"
        return ha_subtype
    return "不明"


# ==========================================
# 環境省ページ取得・PDF解析
# ==========================================
def fetch_page_links() -> tuple[str | None, str, dict[str, str]]:
    """環境省ページから令和8(2026)年シーズン野鳥発生状況PDFのURL・時点表記・報道発表リンクを取得する"""
    resp = requests.get(BASE_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding
    soup = BeautifulSoup(resp.text, "html.parser")

    pdf_url: str | None = None
    as_of = ""
    press_urls: dict[str, str] = {}

    for a_tag in soup.find_all("a", href=True):
        link_text = normalize_text(a_tag.get_text())
        href = a_tag["href"]
        full_url = urljoin(BASE_URL, href)

        # 令和8(2026)年シーズンの野鳥発生状況PDF
        if (
            pdf_url is None
            and href.lower().endswith(".pdf")
            and "野鳥" in link_text
            and "発生状況" in link_text
            and ("令和8" in link_text or "2026" in link_text)
            and not any(k in link_text for k in ["家きん", "飼養鳥", "哺乳類"])
        ):
            pdf_url = full_url
            m_asof = re.search(r"[（(]([^()（）]*現在)[）)]", link_text)
            if m_asof:
                as_of = m_asof.group(1).strip()

        # 個別の報道発表リンク（野鳥国内N例目）
        if "/press/" in full_url and "野鳥" in link_text:
            m_case = re.search(r"野鳥国内(\d+)例目", link_text)
            if m_case:
                press_urls[m_case.group(1)] = full_url

    return pdf_url, as_of, press_urls


def detect_column_map(
    table: list[list[str | None]], debug: bool = False
) -> dict[str, int] | None:
    """環境省 野鳥発生状況PDFの表ヘッダーを走査し、列インデックスを動的特定する"""
    header_rows: list[list[str]] = []
    for row in table[:4]:
        if not row or len(row) < 10:
            continue
        cleaned = [normalize_text(cell) for cell in row]
        if cleaned and (
            re.match(r"^\d+例目$", cleaned[0])
            or cleaned[0] in DASH_CHARS
            or "疑い" in cleaned[0]
            or (len(cleaned) > 1 and re.match(r"^\d+/\d+$", cleaned[1]))
        ):
            break
        header_rows.append(cleaned)
    if not header_rows:
        return None

    col_count = max(len(row) for row in header_rows)
    merged_headers = [""] * col_count
    for row in header_rows:
        for idx, val in enumerate(row):
            if val:
                merged_headers[idx] = (merged_headers[idx] + " " + val).strip()

    joined_header = " ".join(merged_headers)
    if "都道府県" not in joined_header or "市町村" not in joined_header:
        return None

    # 標準レイアウト（17列）をデフォルトとしつつ、ヘッダー文字列から動的上書き
    col_map = {
        "case_no": 0,
        "collection_date": 1,
        "prefecture": 2,
        "pref_case_no": 3,
        "municipality": 4,
        "sample_type": 5,
        "species": 6,
        "rare_species": 7,
        "positive_count": 8,
        "rapid_result": 9,
        "rapid_date": 10,
        "ha_subtype": 11,
        "pathogenicity": 12,
        "confirm_date": 13,
        "final_result": 14,
        "zone_designated": 15,
        "zone_lifted": 16,
    }

    date_cols: list[int] = []
    for idx, h_text in enumerate(merged_headers):
        if "野鳥国内" in h_text:
            col_map["case_no"] = idx
        elif "回収日" in h_text or "採取日" in h_text:
            col_map["collection_date"] = idx
        elif "都道府県内" in h_text:
            col_map["pref_case_no"] = idx
        elif "都道府県" in h_text:
            col_map["prefecture"] = idx
        elif "市町村" in h_text:
            col_map["municipality"] = idx
        elif "検体の種類" in h_text:
            col_map["sample_type"] = idx
        elif "種名" in h_text:
            col_map["species"] = idx
        elif "希少" in h_text:
            col_map["rare_species"] = idx
        elif "陽性個体数" in h_text or "陽性数" in h_text:
            col_map["positive_count"] = idx
        elif "結果判明日" in h_text:
            date_cols.append(idx)
        elif "結果" in h_text:
            col_map["rapid_result"] = idx
        elif "HA亜型" in h_text:
            col_map["ha_subtype"] = idx
        elif "最終判定" in h_text:
            col_map["final_result"] = idx
        elif "病原性" in h_text:
            col_map["pathogenicity"] = idx
        elif "指定日" in h_text:
            col_map["zone_designated"] = idx
        elif "解除日" in h_text:
            col_map["zone_lifted"] = idx

    if len(date_cols) >= 2:
        col_map["rapid_date"] = date_cols[0]
        col_map["confirm_date"] = date_cols[1]
    elif len(date_cols) == 1:
        col_map["confirm_date"] = date_cols[0]

    if debug:
        logger.info("=== [DEBUG] 検出したヘッダー列 ===")
        for i, h in enumerate(merged_headers):
            logger.info(f"  Col[{i}]: {h}")
        logger.info(f"=== [DEBUG] 列マッピング結果: {col_map} ===")

    return col_map


def parse_wildbird_pdf(
    pdf_bytes: bytes,
    press_urls: dict[str, str],
    debug: bool = False,
) -> list[dict]:
    """環境省の野鳥発生状況PDFから陽性確定事例（○例目）をすべて抽出する"""
    cases: list[dict] = []
    active_col_map: dict[str, int] | None = None

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page_idx, page in enumerate(pdf.pages):
            tables = page.extract_tables()
            for table in tables:
                if not table:
                    continue
                detected = detect_column_map(table, debug=(debug and page_idx == 0))
                if detected is not None:
                    active_col_map = detected
                elif active_col_map is None:
                    continue

                for row in table:
                    cleaned = [normalize_text(cell) for cell in row]
                    if len(cleaned) < 10 or not any(cleaned):
                        continue

                    case_idx = active_col_map["case_no"]
                    raw_case_no = cleaned[case_idx] if case_idx < len(cleaned) else ""
                    m_case = re.fullmatch(r"(\d+)例目", raw_case_no)
                    if not m_case:
                        # ヘッダー行・陰性事例（-）・疑い事例は除外（陽性確定のみ対象）
                        continue

                    if debug:
                        logger.info(f"[DEBUG ROW] {cleaned}")

                    def safe_get(key: str) -> str:
                        idx = active_col_map.get(key, -1)
                        val = cleaned[idx] if 0 <= idx < len(cleaned) else ""
                        return "" if is_empty_or_dash(val) else val

                    case_no = int(m_case.group(1))
                    collection_date = safe_get("collection_date") or "不明"
                    pref = safe_get("prefecture") or "不明"
                    pref_case_no = safe_get("pref_case_no") or "不明"
                    city = safe_get("municipality") or "不明"
                    sample_type = safe_get("sample_type") or "不明"
                    species = safe_get("species") or "不明"
                    rare_raw = safe_get("rare_species")
                    is_rare_species = "○" in rare_raw or "〇" in rare_raw

                    pos_raw = safe_get("positive_count")
                    pos_clean = re.sub(r"\(\s*うち\s*(\d+)\s*検体で\s*検出\s*\)", r"（うち\1検体で検出）", pos_raw)
                    pos_num = parse_positive_count(pos_raw)
                    if not pos_clean:
                        pos_clean = "不明"

                    rapid_result = safe_get("rapid_result") or "未実施・記載なし"
                    rapid_date = safe_get("rapid_date")
                    ha_subtype = safe_get("ha_subtype") or "不明"
                    pathogenicity = safe_get("pathogenicity") or "不明"
                    confirm_date = safe_get("confirm_date") or "不明"
                    final_result = safe_get("final_result") or "不明"
                    subtype = extract_subtype(ha_subtype, final_result)
                    zone_designated = safe_get("zone_designated") or "不明"
                    zone_lifted = safe_get("zone_lifted") or "不明"

                    is_lifted = "解除" in zone_lifted and "予定" not in zone_lifted
                    status = "解除済" if is_lifted else "監視区域指定中"

                    cases.append(
                        {
                            "case_no": case_no,
                            "pref_case_no": pref_case_no,
                            "prefecture": pref,
                            "municipality": city,
                            "collection_date": collection_date,
                            "confirm_date": confirm_date,
                            "sample_type": sample_type,
                            "species": species,
                            "is_rare_species": is_rare_species,
                            "positive_count": pos_num,
                            "positive_count_raw": pos_clean,
                            "rapid_test_result": rapid_result,
                            "rapid_test_date": rapid_date,
                            "ha_subtype": ha_subtype,
                            "pathogenicity": pathogenicity,
                            "final_result": final_result,
                            "subtype": subtype,
                            "zone_designated_date": zone_designated,
                            "zone_lifted_date": zone_lifted,
                            "status": status,
                            "moe_press_url": press_urls.get(str(case_no), ""),
                        }
                    )

    cases.sort(key=lambda c: c["case_no"])
    return cases


# ==========================================
# 市町村座標CSV読み込み・座標付与
# ==========================================
def load_municipality_coords(csv_path: str) -> dict[tuple[str, str], tuple[float, float]]:
    """ローカルの市町村座標CSVを読み込み、(都道府県, 市町村) -> (lat, lng) の辞書を返す"""
    coords: dict[tuple[str, str], tuple[float, float]] = {}
    if not os.path.exists(csv_path):
        logger.warning(f"座標CSVが見つかりません: {csv_path}（座標付与をスキップします）")
        return coords

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            pref = normalize_text(row.get("prefecture") or row.get("都道府県名") or row.get("都道府県"))
            city = normalize_text(
                row.get("municipality")
                or row.get("市区町村名")
                or row.get("市区町村")
                or row.get("市町村")
            )
            lat_str = normalize_text(row.get("lat") or row.get("latitude") or row.get("緯度"))
            lng_str = normalize_text(
                row.get("lng") or row.get("lon") or row.get("longitude") or row.get("経度")
            )

            if not (pref and city and lat_str and lng_str):
                continue
            try:
                lat, lng = float(lat_str), float(lng_str)
            except ValueError:
                continue

            coords[(pref, city)] = (lat, lng)
            city_no_gun = re.sub(r"^.+?郡", "", city)
            if city_no_gun != city:
                coords.setdefault((pref, city_no_gun), (lat, lng))

    return coords


def attach_coordinates(
    cases: list[dict], coords_map: dict[tuple[str, str], tuple[float, float]]
) -> None:
    """各事例に正確な緯度・経度（lat, lng）を付与する（同一市町村の重複時は円状に微小オフセット）"""
    used_count: dict[tuple[str, str], int] = {}

    for case in cases:
        pref = normalize_text(case.get("prefecture"))
        city = normalize_text(case.get("municipality"))
        city_no_gun = re.sub(r"^.+?郡", "", city)

        coord = coords_map.get((pref, city)) or coords_map.get((pref, city_no_gun))

        if not coord and "市" in city:
            city_only = city.split("市")[0] + "市"
            coord = coords_map.get((pref, city_only))

        if coord:
            key = (pref, city)
            count = used_count.get(key, 0)
            used_count[key] = count + 1

            if count == 0:
                lat, lng = coord
            else:
                ring = (count - 1) // 6 + 1
                angle = ((count - 1) % 6) * (2.0 * math.pi / 6.0)
                radius = 0.012 * ring
                lat = coord[0] + math.sin(angle) * radius
                lng = coord[1] + math.cos(angle) * radius

            case["lat"] = round(lat, 6)
            case["lng"] = round(lng, 6)
        else:
            case["lat"] = None
            case["lng"] = None
            if pref or city:
                logger.warning(f"座標未一致: {pref} {city}")


# ==========================================
# 単一HTML生成
# ==========================================
def build_standalone_html(
    output_data: dict,
    template_path: str = TEMPLATE_HTML,
    output_path: str = OUTPUT_HTML,
) -> None:
    """テンプレートHTMLにJSONデータを直接埋め込み、単一HTMLを出力する"""
    if not os.path.exists(template_path):
        logger.warning(f"HTMLテンプレートが見つかりません: {template_path}")
        return

    with open(template_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    placeholder = "/*__HPAI_DATA__*/ null"
    if placeholder not in html_content:
        logger.warning(f"テンプレート内にプレースホルダ '{placeholder}' が見つかりません。")
        return

    json_str = json.dumps(output_data, ensure_ascii=False).replace("</", "<\\/")
    final_html = html_content.replace(placeholder, json_str, 1)

    parent_dir = os.path.dirname(output_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(final_html)

    logger.info(f"単一HTML出力完了: {output_path}")


# ==========================================
# 差分検知（ログ出力のみ・通知無効）
# ==========================================
def load_previous_cases(json_path: str = OUTPUT_JSON) -> list[dict]:
    """前回のJSONから事例リストを読み込む"""
    if not os.path.exists(json_path):
        return []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            return json.load(f).get("cases", [])
    except Exception:
        return []


def summarize_changes(old_cases: list[dict], new_cases: list[dict]) -> list[str]:
    """前回データと比較し、変更サマリーリストを返す"""
    old_map = {str(c.get("case_no")): c for c in old_cases}
    changes: list[str] = []

    for c in new_cases:
        key = str(c.get("case_no"))
        loc = f"{c.get('prefecture', '')}{c.get('municipality', '')}"
        if key not in old_map:
            changes.append(
                f"【新規確定】野鳥{key}例目 {loc}（{c.get('species', '不明')} / {c.get('sample_type', '不明')}）"
            )
        else:
            prev = old_map[key]
            if (
                prev.get("status") != c.get("status")
                or prev.get("final_result") != c.get("final_result")
                or prev.get("zone_lifted_date") != c.get("zone_lifted_date")
            ):
                changes.append(
                    f"【情報更新】野鳥{key}例目 {loc}：{c.get('status')} / {c.get('final_result')}"
                )
    return changes


# ==========================================
# 状態管理・メイン処理
# ==========================================
def load_previous_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="令和8(2026)年シーズン 野鳥の高病原性鳥インフルエンザ監視スクリプト"
    )
    parser.add_argument(
        "--debug", action="store_true", help="PDFの列構成と抽出行をログに表示する"
    )
    parser.add_argument(
        "--force", action="store_true", help="前回と変更がなくても強制的に再解析する"
    )
    args = parser.parse_args()

    logger.info("監視チェック開始（環境省・野鳥）")
    pdf_url, as_of, press_urls = fetch_page_links()
    if not pdf_url:
        logger.warning("令和8(2026)年シーズンの野鳥発生状況PDFのリンクが見つかりませんでした。")
        return

    pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=30)
    pdf_resp.raise_for_status()
    pdf_bytes = pdf_resp.content
    pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()

    prev_state = load_previous_state()
    prev_cases = load_previous_cases(OUTPUT_JSON)
    pdf_changed = (
        prev_state.get("pdf_hash") != pdf_hash
        or prev_state.get("pdf_url") != pdf_url
    )

    if (
        not args.force
        and not pdf_changed
        and os.path.exists(OUTPUT_JSON)
        and os.path.exists(OUTPUT_HTML)
    ):
        logger.info("発生状況PDFに変動はありません。処理を終了します。")
        return

    logger.info(f"PDFを解析します: {pdf_url} ({as_of or '時点記載なし'})")
    cases = parse_wildbird_pdf(pdf_bytes, press_urls, debug=args.debug)

    # ローカルの市町村座標CSVから緯度・経度を付与
    coords_map = load_municipality_coords(COORDS_CSV)
    attach_coordinates(cases, coords_map)

    if not args.force and not pdf_changed and cases == prev_cases:
        logger.info("発生状況データに変動はありません。処理を終了します。")
        return

    output_data = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of or "不明",
        "source_page": BASE_URL,
        "source_pdf": pdf_url,
        "total_records": len(cases),
        "cases": cases,
    }

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output_data, f, ensure_ascii=False, indent=2)

    # 最新データを埋め込んだ単一HTML（index.html）を生成
    build_standalone_html(output_data)

    changes = summarize_changes(prev_cases, cases)
    if changes:
        logger.info(f"更新検知（{len(changes)}件の変動）:")
        for line in changes[:10]:
            logger.info(f"  {line}")
        if len(changes) > 10:
            logger.info(f"  ...ほか {len(changes) - 10} 件")

    save_state(
        {
            "pdf_url": pdf_url,
            "pdf_hash": pdf_hash,
            "as_of": as_of or "不明",
            "last_updated": output_data["updated_at"],
        }
    )
    logger.info(f"JSON出力完了: {OUTPUT_JSON}（抽出件数: {len(cases)}件）")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("監視処理中に予期せぬエラーが発生しました。")
        raise
