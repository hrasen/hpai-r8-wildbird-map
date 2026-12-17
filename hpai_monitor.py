import argparse
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import time
import unicodedata
from collections import Counter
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
HTML_PLACEHOLDER = "/*__HPAI_DATA__*/ null"
EMBEDDED_DATA_MARKER = "const EMBEDDED_DATA = "

# 通知はオーナー指示により無効化
ENABLE_DESKTOP_NOTIFY = False
ENABLE_GMAIL_NOTIFY = False

# 必須列（環境省 野鳥発生状況PDFの表構造検証用）
REQUIRED_COLUMNS = (
    "case_no",
    "collection_date",
    "prefecture",
    "municipality",
    "sample_type",
    "species",
    "positive_count",
    "ha_subtype",
    "confirm_date",
    "final_result",
    "zone_designated",
    "zone_lifted",
)

# 出力JSON・HTML埋め込みデータの各事例で必須の文字列項目
REQUIRED_CASE_STR_FIELDS = (
    "prefecture",
    "municipality",
    "collection_date",
    "confirm_date",
    "sample_type",
    "species",
    "ha_subtype",
    "final_result",
    "status",
)

# 表の見出し行を判定するキーワード
HEADER_KEYWORDS = (
    "発生状況",
    "野鳥国内",
    "回収日",
    "採取日",
    "都道府県",
    "市町村",
    "検体情報",
    "検体の種類",
    "種名",
    "陽性個体数",
    "陽性数",
    "簡易検査",
    "遺伝子検査",
    "HA亜型",
    "最終判定",
    "野鳥監視重点区域",
    "指定日",
    "解除日",
)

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


# 環境省ページは GitHub Actions のIPに一時的に 403/429/5xx を返すことがある。
# 一過性の拒否で失敗扱いにしないよう、待ち時間を伸ばしながら再試行する。
RETRY_STATUS = {403, 408, 429, 500, 502, 503, 504}
RETRY_WAITS = (15, 45, 90)


def get_with_retry(url: str, timeout: int = 30) -> requests.Response:
    attempts = len(RETRY_WAITS) + 1
    for i in range(attempts):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code in RETRY_STATUS and i < attempts - 1:
                logger.warning(
                    "HTTP %s for %s (attempt %d/%d), retrying in %ds",
                    resp.status_code, url, i + 1, attempts, RETRY_WAITS[i],
                )
                time.sleep(RETRY_WAITS[i])
                continue
            resp.raise_for_status()
            return resp
        except (requests.ConnectionError, requests.Timeout) as exc:
            if i >= attempts - 1:
                raise
            logger.warning(
                "%s for %s (attempt %d/%d), retrying in %ds",
                type(exc).__name__, url, i + 1, attempts, RETRY_WAITS[i],
            )
            time.sleep(RETRY_WAITS[i])
    raise RuntimeError("unreachable")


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
    m_det = re.search(r"うち\s*(\d+)\s*検体\s*で?\s*検出", cleaned)
    if m_det:
        return int(m_det.group(1))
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


def compute_data_hash(data: dict) -> str:
    """発行データの内容（updated_atを除く）から一意なSHA-256識別子を算出する"""
    canonical = {
        "as_of": data.get("as_of"),
        "source_page": data.get("source_page"),
        "source_pdf": data.get("source_pdf"),
        "total_records": data.get("total_records"),
        "cases": data.get("cases"),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ==========================================
# 環境省ページ取得・PDF解析・検証
# ==========================================
def fetch_page_links() -> tuple[str | None, str, dict[str, str]]:
    """環境省ページから令和8(2026)年シーズン野鳥発生状況PDFのURL・時点表記・報道発表リンクを取得する"""
    resp = get_with_retry(BASE_URL, timeout=30)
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


def _is_data_row_preview(cleaned: list[str]) -> bool:
    """正規化済み行がデータ行（陽性確定・陰性・疑い事例）の形式かを判定する"""
    if not cleaned:
        return False
    first = cleaned[0]
    if re.match(r"^\d+例目$", first) or first in DASH_CHARS or "疑い" in first:
        return True
    if len(cleaned) > 1 and re.match(r"^\d+/\d+$", cleaned[1]):
        return True
    return False


def table_has_header_rows(table: list[list[str | None]]) -> bool:
    """表の先頭付近に見出し行が含まれるかを判定する"""
    for row in table[:4]:
        if not row:
            continue
        cleaned = [normalize_text(cell) for cell in row]
        if not any(cleaned):
            continue
        if _is_data_row_preview(cleaned):
            return False
        joined = " ".join(cleaned)
        if any(k in joined for k in HEADER_KEYWORDS):
            return True
    return False


def is_valid_continuation_table(
    table: list[list[str | None]],
    col_map: dict[str, int],
    expected_col_count: int,
) -> bool:
    """見出しのない表が、前ページと同一レイアウトの続きであることを構造で確認する"""
    if not table or expected_col_count <= 0:
        return False
    if table_has_header_rows(table):
        return False

    checked_rows = 0
    for row in table:
        if not row:
            continue
        cleaned = [normalize_text(cell) for cell in row]
        if not any(cleaned):
            continue
        if len(cleaned) != expected_col_count:
            return False

        def at(key: str) -> str:
            idx = col_map[key]
            return cleaned[idx] if 0 <= idx < len(cleaned) else ""

        case_val = at("case_no")
        date_val = at("collection_date")
        pref_val = at("prefecture")
        if not (
            re.fullmatch(r"\d+例目", case_val)
            or case_val in DASH_CHARS
            or "疑い" in case_val
        ):
            return False
        if not re.fullmatch(r"\d+/\d+", date_val):
            return False
        if not re.search(r"(?:北海道|東京都|(?:京都|大阪)府|.+県)$", pref_val):
            return False
        checked_rows += 1

    return checked_rows > 0


def detect_column_map(
    table: list[list[str | None]], debug: bool = False
) -> dict[str, int] | None:
    """環境省 野鳥発生状況PDFの表ヘッダーを走査し、必須列インデックスを動的特定する"""
    header_rows: list[list[str]] = []
    for row in table[:4]:
        if not row or len(row) < 10:
            continue
        cleaned = [normalize_text(cell) for cell in row]
        if _is_data_row_preview(cleaned):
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

    col_map: dict[str, int] = {}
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

    missing = [key for key in REQUIRED_COLUMNS if key not in col_map]
    if missing:
        if debug:
            logger.warning(f"[DEBUG] 必須列不足のため検出失敗: {missing}")
        return None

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
) -> tuple[list[dict], bool]:
    """環境省の野鳥発生状況PDFから陽性確定事例（○例目）を抽出し、(事例リスト, 有効表検出フラグ) を返す"""
    cases: list[dict] = []
    active_col_map: dict[str, int] | None = None
    active_col_count = 0
    found_valid_table = False

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page_idx, page in enumerate(pdf.pages):
            tables = page.extract_tables()
            for table_idx, table in enumerate(tables):
                if not table:
                    continue

                has_header = table_has_header_rows(table)
                detected = detect_column_map(table, debug=(debug and page_idx == 0))

                if detected is not None:
                    active_col_map = detected
                    active_col_count = max(len(r) for r in table if r)
                    found_valid_table = True
                elif has_header:
                    raise ValueError(
                        f"ページ{page_idx + 1}の表{table_idx + 1}に見出し行がありますが、必須列を検出できませんでした。"
                        f"表形式変更の可能性があるため既存出力を保持して終了します。"
                    )
                elif active_col_map is not None and is_valid_continuation_table(
                    table, active_col_map, active_col_count
                ):
                    if debug:
                        logger.info(
                            f"[DEBUG] ページ{page_idx + 1}の表{table_idx + 1}を同一レイアウトの続きとして解析します。"
                        )
                else:
                    raise ValueError(
                        f"ページ{page_idx + 1}の表{table_idx + 1}の見出しまたは同一レイアウト構造を確認できませんでした。"
                        f"既存出力を保持して終了します。"
                    )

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
                    pos_clean = re.sub(
                        r"\(\s*うち\s*(\d+)\s*検体で\s*検出\s*\)",
                        r"（うち\1検体で検出）",
                        pos_raw,
                    )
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

    return cases, found_valid_table


def validate_parsed_cases(
    cases: list[dict],
    found_valid_table: bool,
    baseline_count: int | None,
    baseline_max_case_no: int | None,
    has_existing_artifacts: bool,
    allow_decrease: bool = False,
) -> None:
    """抽出結果の妥当性（表検出・0件拒否・番号の一意性/連続性・前回基準比の後退）を検証する"""
    if not found_valid_table:
        raise ValueError(
            "PDFから必須列を含む野鳥発生状況の表を検出できませんでした。既存出力を保持して終了します。"
        )

    if not cases:
        raise ValueError(
            "PDFから陽性確定事例を1件も抽出できませんでした（0件）。異常なPDFの可能性があるため既存出力を保持して終了します。"
        )

    raw_nos = [c["case_no"] for c in cases]
    counts = Counter(raw_nos)
    duplicates = sorted(no for no, cnt in counts.items() if cnt > 1)
    if duplicates:
        raise ValueError(
            f"抽出された事例番号に重複があります: {duplicates}。既存出力を保持して終了します。"
        )

    sorted_nos = sorted(raw_nos)
    expected_nos = list(range(1, len(sorted_nos) + 1))
    if sorted_nos != expected_nos:
        missing = sorted(set(range(1, max(sorted_nos) + 1)) - set(sorted_nos))
        raise ValueError(
            f"抽出された事例番号が1からの連番になっていません"
            f"（抽出数: {len(sorted_nos)}件, 最小: {min(sorted_nos)}, 最大: {max(sorted_nos)}, 欠番例: {missing[:10]}）。"
            f"既存出力を保持して終了します。"
        )

    # 既存の出力ファイルが存在するにもかかわらず前回の基準値を一切復元できない場合は、
    # 破損したコピーを初回取得と同等に扱って上書きしないよう明示的に拒否する
    if has_existing_artifacts and (baseline_count is None or baseline_max_case_no is None):
        if not allow_decrease:
            raise ValueError(
                "既存の出力ファイルが存在しますが、前回の件数・最大事例番号をJSON・HTML・状態ファイルのいずれからも復元できませんでした。"
                "破損コピーへの誤上書きを防ぐため処理を中止します。内容を確認のうえ更新する場合は --allow-decrease を指定してください。"
            )

    if baseline_count is not None and baseline_max_case_no is not None:
        new_count = len(cases)
        new_max = max(sorted_nos)
        if not allow_decrease and (new_count < baseline_count or new_max < baseline_max_case_no):
            raise ValueError(
                f"事例数または最大事例番号が前回より減少しました"
                f"（前回基準: {baseline_count}件 / 最大{baseline_max_case_no}例目 -> 今回: {new_count}件 / 最大{new_max}例目）。"
                f"途中までのPDFや欠損の可能性があるため既存出力を保持します。"
                f"環境省の公表訂正による減少の場合は --allow-decrease を指定して実行してください。"
            )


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
# 生成物検証・単一HTML生成・ロールバック付き置換
# ==========================================
def validate_payload_dict(data: object) -> bool:
    """データJSON／HTML埋込JSONの辞書構造・事例番号連番・必須項目を検証する"""
    if not isinstance(data, dict):
        return False
    source_pdf = data.get("source_pdf")
    if not isinstance(source_pdf, str) or not source_pdf.strip():
        return False
    cases = data.get("cases")
    if not isinstance(cases, list) or len(cases) == 0:
        return False
    if data.get("total_records") != len(cases):
        return False

    case_nos: list[int] = []
    for c in cases:
        if not isinstance(c, dict):
            return False
        no = c.get("case_no")
        if not isinstance(no, int) or isinstance(no, bool) or no < 1:
            return False
        for field in REQUIRED_CASE_STR_FIELDS:
            val = c.get(field)
            if not isinstance(val, str) or not val.strip():
                return False
        case_nos.append(no)

    if sorted(case_nos) != list(range(1, len(case_nos) + 1)):
        return False
    return True


def load_valid_json_file(json_path: str) -> tuple[bool, dict | None]:
    """既存データJSONを読み込んで構造検証し、(有効フラグ, data) を返す"""
    if not os.path.exists(json_path):
        return False, None
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False, None

    if not validate_payload_dict(data):
        return False, None
    return True, data


def load_valid_html_file(html_path: str) -> tuple[bool, dict | None]:
    """既存HTMLの埋込JSON（EMBEDDED_DATA）を実際にデコード・構造検証し、(有効フラグ, data) を返す"""
    if not os.path.exists(html_path):
        return False, None
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return False, None

    if not content.strip() or HTML_PLACEHOLDER in content or "</html>" not in content:
        return False, None

    marker_pos = content.find(EMBEDDED_DATA_MARKER)
    if marker_pos == -1:
        return False, None

    json_start = marker_pos + len(EMBEDDED_DATA_MARKER)
    while json_start < len(content) and content[json_start].isspace():
        json_start += 1
    if json_start >= len(content) or content[json_start] != "{":
        return False, None

    try:
        decoder = json.JSONDecoder()
        data, end_idx = decoder.raw_decode(content, json_start)
    except Exception:
        return False, None

    tail = content[end_idx:].lstrip()
    if not tail.startswith(";"):
        return False, None

    if not validate_payload_dict(data):
        return False, None
    return True, data


def load_valid_state_file(state_path: str) -> tuple[bool, dict | None]:
    """既存状態ファイルを読み込んで基本構造を検証し、(有効フラグ, state) を返す"""
    if not os.path.exists(state_path):
        return False, None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        return False, None

    if not isinstance(state, dict):
        return False, None
    if not isinstance(state.get("pdf_hash"), str) or not state["pdf_hash"].strip():
        return False, None
    if not isinstance(state.get("pdf_url"), str) or not state["pdf_url"].strip():
        return False, None
    return True, state


def are_outputs_consistent(
    json_data: dict | None,
    html_data: dict | None,
    state_data: dict | None,
) -> bool:
    """JSON・HTML埋込データ・状態ファイルの3者間でデータ識別子と件数・最大番号が一致するか確認する"""
    if json_data is None or html_data is None or state_data is None:
        return False

    json_hash = compute_data_hash(json_data)
    html_hash = compute_data_hash(html_data)
    if json_hash != html_hash:
        return False

    json_count = json_data["total_records"]
    html_count = html_data["total_records"]
    if json_count != html_count:
        return False

    max_case_no = max(c["case_no"] for c in json_data["cases"])
    if state_data.get("data_hash") != json_hash:
        return False
    if state_data.get("total_records") != json_count:
        return False
    if state_data.get("max_case_no") != max_case_no:
        return False
    return True


def resolve_baseline(
    json_data: dict | None,
    html_data: dict | None,
    state_data: dict | None,
) -> tuple[int | None, int | None, list[dict]]:
    """有効なJSON・HTML埋込データ・状態ファイルから前回の件数・最大事例番号・比較用事例リストを復元する"""
    counts: list[int] = []
    max_nos: list[int] = []
    prev_cases: list[dict] = []

    if json_data is not None:
        cases = json_data["cases"]
        counts.append(len(cases))
        max_nos.append(max(c["case_no"] for c in cases))
        prev_cases = cases

    if html_data is not None:
        cases = html_data["cases"]
        counts.append(len(cases))
        max_nos.append(max(c["case_no"] for c in cases))
        if not prev_cases:
            prev_cases = cases

    if state_data is not None:
        st_count = state_data.get("total_records")
        st_max = state_data.get("max_case_no")
        if isinstance(st_count, int) and not isinstance(st_count, bool) and st_count > 0:
            counts.append(st_count)
        if isinstance(st_max, int) and not isinstance(st_max, bool) and st_max > 0:
            max_nos.append(st_max)

    baseline_count = max(counts) if counts else None
    baseline_max = max(max_nos) if max_nos else None
    return baseline_count, baseline_max, prev_cases


def render_standalone_html(
    output_data: dict,
    template_path: str = TEMPLATE_HTML,
) -> str:
    """テンプレートHTMLにJSONデータを埋め込み、生成HTMLをデコード検証して文字列で返す"""
    if not os.path.exists(template_path):
        raise FileNotFoundError(f"HTMLテンプレートが見つかりません: {template_path}")

    with open(template_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    if HTML_PLACEHOLDER not in html_content:
        raise ValueError(
            f"テンプレート '{template_path}' 内に埋込プレースホルダ '{HTML_PLACEHOLDER}' が見つかりません。"
        )

    json_str = json.dumps(output_data, ensure_ascii=False).replace("</", "<\\/")
    final_html = html_content.replace(HTML_PLACEHOLDER, json_str, 1)

    if HTML_PLACEHOLDER in final_html or "</html>" not in final_html:
        raise ValueError("生成したHTMLの検証に失敗しました。")

    return final_html


def write_all_outputs_atomically(
    output_data: dict,
    final_html: str,
    state_data: dict,
    json_path: str = OUTPUT_JSON,
    html_path: str = OUTPUT_HTML,
    state_path: str = STATE_FILE,
) -> None:
    """全出力を一時ファイルに生成・整合検証したうえで置換し、途中失敗時は置換済みファイルをロールバックする"""
    targets = [
        (json_path, f"{json_path}.tmp", f"{json_path}.bak"),
        (html_path, f"{html_path}.tmp", f"{html_path}.bak"),
        (state_path, f"{state_path}.tmp", f"{state_path}.bak"),
    ]
    replaced: list[tuple[str, str, bool]] = []

    try:
        for path, _, _ in targets:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)

        # 1. 一時ファイルへ書き出し
        with open(targets[0][1], "w", encoding="utf-8") as f:
            json.dump(output_data, f, ensure_ascii=False, indent=2)
        with open(targets[1][1], "w", encoding="utf-8") as f:
            f.write(final_html)
        with open(targets[2][1], "w", encoding="utf-8") as f:
            json.dump(state_data, f, ensure_ascii=False, indent=2)

        # 2. 全一時ファイルの構造・3者整合性を検証
        ok_json, tmp_json_data = load_valid_json_file(targets[0][1])
        ok_html, tmp_html_data = load_valid_html_file(targets[1][1])
        ok_state, tmp_state_data = load_valid_state_file(targets[2][1])
        if not (ok_json and ok_html and ok_state):
            raise ValueError("一時出力ファイルの構造検証に失敗しました。")
        if not are_outputs_consistent(tmp_json_data, tmp_html_data, tmp_state_data):
            raise ValueError("一時出力ファイル間の整合性検証に失敗しました。")

        # 3. 置換前に既存ファイルのバックアップを作成
        existed_map: dict[str, bool] = {}
        for path, _, bak in targets:
            existed = os.path.exists(path)
            existed_map[path] = existed
            if existed:
                shutil.copy2(path, bak)

        # 4. 置換実行（状態ファイルを最後に更新）。途中失敗時は置換済みを元に戻す
        for path, tmp, bak in targets:
            os.replace(tmp, path)
            replaced.append((path, bak, existed_map[path]))
    except Exception:
        for path, bak, existed in reversed(replaced):
            try:
                if existed and os.path.exists(bak):
                    try:
                        os.replace(bak, path)
                    except OSError:
                        shutil.copy2(bak, path)
                elif not existed and os.path.exists(path):
                    os.remove(path)
            except Exception as rb_err:
                logger.error(f"ロールバックに失敗しました ({path}): {rb_err}")
        raise
    finally:
        for _, tmp, bak in targets:
            for extra in (tmp, bak):
                if os.path.exists(extra):
                    try:
                        os.remove(extra)
                    except OSError:
                        pass


# ==========================================
# 差分検知（ログ出力のみ・通知無効）
# ==========================================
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
# メイン処理
# ==========================================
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
    parser.add_argument(
        "--allow-decrease",
        action="store_true",
        help="環境省の公表訂正等で事例数・最大事例番号が減少した場合や基準復元不能時に更新を許可する",
    )
    args = parser.parse_args()

    logger.info("監視チェック開始（環境省・野鳥）")
    pdf_url, as_of, press_urls = fetch_page_links()
    if not pdf_url:
        raise RuntimeError(
            "令和8(2026)年シーズンの野鳥発生状況PDFのリンクが見つかりませんでした。"
        )

    pdf_resp = get_with_retry(pdf_url, timeout=45)
    pdf_bytes = pdf_resp.content
    pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()

    has_existing_artifacts = any(
        os.path.exists(p) for p in (OUTPUT_JSON, OUTPUT_HTML, STATE_FILE)
    )
    state_valid, prev_state = load_valid_state_file(STATE_FILE)
    json_valid, prev_json_data = load_valid_json_file(OUTPUT_JSON)
    html_valid, prev_html_data = load_valid_html_file(OUTPUT_HTML)
    outputs_consistent = (
        state_valid
        and json_valid
        and html_valid
        and are_outputs_consistent(prev_json_data, prev_html_data, prev_state)
    )

    pdf_changed = (
        not state_valid
        or prev_state is None
        or prev_state.get("pdf_hash") != pdf_hash
        or prev_state.get("pdf_url") != pdf_url
    )

    if not args.force and not pdf_changed and outputs_consistent:
        logger.info("発生状況PDFに変動はありません。処理を終了します。")
        return

    if not outputs_consistent and not pdf_changed:
        logger.warning(
            "既存出力に欠落・破損またはファイル間不整合を検出しました"
            "（json=%s, html=%s, state=%s, consistent=%s）。再生成します。",
            json_valid,
            html_valid,
            state_valid,
            outputs_consistent,
        )

    baseline_count, baseline_max_case_no, prev_cases = resolve_baseline(
        prev_json_data, prev_html_data, prev_state
    )

    logger.info(f"PDFを解析します: {pdf_url} ({as_of or '時点記載なし'})")
    cases, found_valid_table = parse_wildbird_pdf(pdf_bytes, press_urls, debug=args.debug)

    # 書き込み前に表構造・番号連続性・前回基準比の後退を検証（--force 時も必ず実施）
    validate_parsed_cases(
        cases,
        found_valid_table=found_valid_table,
        baseline_count=baseline_count,
        baseline_max_case_no=baseline_max_case_no,
        has_existing_artifacts=has_existing_artifacts,
        allow_decrease=args.allow_decrease,
    )
    cases.sort(key=lambda c: c["case_no"])

    # ローカルの市町村座標CSVから緯度・経度を付与
    coords_map = load_municipality_coords(COORDS_CSV)
    attach_coordinates(cases, coords_map)

    output_data = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of or "不明",
        "source_page": BASE_URL,
        "source_pdf": pdf_url,
        "total_records": len(cases),
        "cases": cases,
    }

    # テンプレート検証と単一HTML生成（異常時はここで例外送出し既存ファイルを保護）
    final_html = render_standalone_html(output_data, template_path=TEMPLATE_HTML)

    data_hash = compute_data_hash(output_data)
    state_data = {
        "pdf_url": pdf_url,
        "pdf_hash": pdf_hash,
        "as_of": as_of or "不明",
        "total_records": len(cases),
        "max_case_no": max(c["case_no"] for c in cases),
        "data_hash": data_hash,
        "last_updated": output_data["updated_at"],
    }

    # 全出力の生成・整合検証を終えてから置換（途中失敗時はロールバック、状態ファイルは最後に更新）
    write_all_outputs_atomically(output_data, final_html, state_data)
    logger.info(f"単一HTML出力完了: {OUTPUT_HTML}")

    changes = summarize_changes(prev_cases, cases)
    if changes:
        logger.info(f"更新検知（{len(changes)}件の変動）:")
        for line in changes[:10]:
            logger.info(f"  {line}")
        if len(changes) > 10:
            logger.info(f"  ...ほか {len(changes) - 10} 件")

    logger.info(f"JSON出力完了: {OUTPUT_JSON}（抽出件数: {len(cases)}件）")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("監視処理中にエラーが発生しました。")
        raise
