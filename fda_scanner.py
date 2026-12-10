import requests
from datetime import date, timedelta, datetime
from bs4 import BeautifulSoup
import re
import yfinance as yf
import time
import os
import html
import tempfile
from deep_translator import GoogleTranslator, MyMemoryTranslator
# ============================================================
# 环境配置
# ============================================================
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
DB_FILE = "seen_orphan_drugs.txt"
FDA_URL = ( "https://www.accessdata.fda.gov/scripts/" "opdlisting/oopd/OOPD_Results.cfm" )
# 孤儿药搜索页（GET 可直接打开）。注意 OOPD_Results.cfm 是 POST
# 搜索结果页，直接 GET 打开会返回 FDA 官方错误页（503 Accessdata Error），
# 所以推送里的链接不能用它；没有 cfgridkey 时退到这个搜索页。
FDA_SEARCH_URL = ( "https://www.accessdata.fda.gov/scripts/" "opdlisting/oopd/index.cfm" )
# 单条记录详情页。cfgridkey 不在 Detailed 格式里，只能从 Short 格式
# 结果表的 javascript:openDetail(XXXXXXX) 链接里拿，见 parse_short_keys。
FDA_DETAIL_URL = ( "https://www.accessdata.fda.gov/scripts/" "opdlisting/oopd/detailedIndex.cfm" )
HEADERS = { "User-Agent": "Mozilla/5.0" }
# FDA 请求配置
REQUEST_CONNECT_TIMEOUT = 15
REQUEST_READ_TIMEOUT = 90
# 最多请求次数（包含第一次）
FDA_MAX_RETRIES = 4
# 重试等待时间（秒）
FDA_RETRY_DELAYS = [5, 15, 30]
# 可重试的 HTTP 状态码
FDA_RETRY_STATUS_CODES = { 429, 500, 502, 503, 504 }
# Telegram 消息长度预留空间
TELEGRAM_MAX_LENGTH = 3000
# ============================================================
# 日期转换
# ============================================================
def convert_date_to_chinese(date_str):
    """将 MM/DD/YYYY 转换为中文日期"""
    try:
        dt = datetime.strptime( date_str.strip(), "%m/%d/%Y" )
        return f"{dt.year}年{dt.month}月{dt.day}日"
    except Exception:
        return date_str
# ============================================================
# 翻译（多源轮番，全部失败才返回英文原文）
# ============================================================
def translate_text(text):
    """英译中：Google -> MyMemory -> MyMemory 直连 API，全部失败返回原文"""
    if not text:
        return text
    # 1. Google（deep_translator），限流时等 3 秒再试一次
    for attempt in range(2):
        try:
            result = GoogleTranslator(source="en", target="zh-CN").translate(text)
            if result and result.strip():
                return result.strip()
            break
        except Exception as e:
            print(f"翻译失败 [Google 第{attempt + 1}次]: {e}")
            if attempt == 0:
                time.sleep(3)
    # 2. MyMemory（deep_translator）
    try:
        result = MyMemoryTranslator(source="en-US", target="zh-CN").translate(text)
        if result and result.strip() and result.strip().upper() != text.strip().upper():
            return result.strip()
        print("翻译失败 [MyMemory]: 原样返回或为空，未翻译")
    except Exception as e:
        print(f"翻译失败 [MyMemory]: {e}")
    # 3. MyMemory 直连 API
    try:
        resp = requests.get("https://api.mymemory.translated.net/get", params={"q": text, "langpair": "en|zh-CN"}, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if data.get("responseStatus") != 200:
            raise RuntimeError(f"MyMemory responseStatus={data.get('responseStatus')}")
        result = (data.get("responseData") or {}).get("translatedText", "")
        if not result or not result.strip():
            raise RuntimeError("MyMemory 返回空翻译")
        result = result.strip()
        if result.upper() == text.strip().upper():
            raise RuntimeError("MyMemory 原样返回，未翻译")
        if "LIMIT EXCEEDED" in result.upper() or "NO QUERY" in result.upper():
            raise RuntimeError(f"MyMemory 限流: {result}")
        return result
    except Exception as e:
        print(f"翻译失败 [MyMemory 直连]: {e}")
    print(f"翻译全部失败，保留英文原文: {text}")
    return text
# ============================================================
# Telegram 推送
# ============================================================
def send_tg_message(text):
    """向所有 Telegram 目标推送消息，失败时抛出异常"""
    if not text:
        return
    if not TG_TOKEN or not TG_CHAT_ID:
        raise RuntimeError( "Telegram 配置缺失：TG_TOKEN 或 TG_CHAT_ID" )
    target_ids = [ chat_id.strip() for chat_id in TG_CHAT_ID.split(",") if chat_id.strip() ]
    if not target_ids:
        raise RuntimeError( "TG_CHAT_ID 中没有有效的 Chat ID" )
    url = ( f"https://api.telegram.org/" f"bot{TG_TOKEN}/sendMessage" )
    errors = []
    for chat_id in target_ids:
        try:
            response = requests.post( url, json={ "chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": False }, timeout=20 )
            response.raise_for_status()
            result = response.json()
            if not result.get("ok"):
                raise RuntimeError( f"Telegram API 返回错误: {result}" )
            print( f"Telegram 推送成功: {chat_id}" )
        except Exception as e:
            print( f"Telegram 推送失败 [{chat_id}]: {e}" )
            errors.append( f"{chat_id}: {e}" )
    if errors:
        raise RuntimeError( "Telegram 推送失败:\n" + "\n".join(errors) )
# ============================================================
# Telegram 长消息拆分
# ============================================================
def send_messages_in_chunks(header, blocks, footer):
    """按照 Telegram 消息长度限制拆分推送"""
    if not blocks:
        return
    messages = []
    current_blocks = []
    for block in blocks:
        candidate_blocks = current_blocks + [block]
        candidate = ( header + "\n\n" + "\n\n".join(candidate_blocks)   # ← 改这里
            + footer
        )
        if len(candidate) > TELEGRAM_MAX_LENGTH and current_blocks:
            messages.append( header + "\n\n" + "\n\n".join(current_blocks)   # ← 改这里
                + footer
            )
            current_blocks = [block]
        else:
            current_blocks.append(block)
    if current_blocks:
        messages.append( header + "\n\n" + "\n\n".join(current_blocks)       # ← 改这里
            + footer
        )
    for index, message in enumerate(messages, 1):
        if len(messages) > 1:
            message += ( f"\n\n<i>消息分段: " f"{index}/{len(messages)}</i>" )
        send_tg_message(message)
# ============================================================
# 公司名称标准化与匹配
# ============================================================
def normalize_name(name):
    """清理全球公司后缀，提取核心名称"""
    if not name:
        return []
    suffixes = ( r'\b(inc|corp|corporation|ltd|limited|llc|co|' r'company|plc|lp|gmbh|sas|s\.a\.s|s\.a|' r'bv|nv|ag|ads|se)\b' )
    clean_str = re.sub( rf'(?i){suffixes}|\.|,|-|!', ' ', name )
    return [ word for word in clean_str.upper().split() if len(word) > 1 ]
def is_company_match(app_name, yf_name):
    """匹配核心名称"""
    app_words = normalize_name(app_name)
    yf_words = normalize_name(yf_name)
    if not app_words or not yf_words:
        return False
    if ( app_words[0] not in yf_words[0] and yf_words[0] not in app_words[0] ):
        return False
    overlap = set(app_words).intersection( set(yf_words) )
    return len(overlap) >= 1
# ============================================================
# Yahoo Finance 公司检索
# ============================================================
def get_stock_info_smart(name):
    """
    返回三种状态：

    match:
        找到符合条件的美股公司。

    no_match:
        检索成功，但没有符合条件的公司。

    error:
        查询过程中出现异常，下次重新尝试。
    """
    try:
        core_words = normalize_name(name)
        if not core_words:
            return { "status": "no_match" }
        search_q = " ".join( core_words[:2] )
        print( f"Yahoo Finance 搜索: {search_q}" )
        search = yf.Search( search_q, max_results=6 )
        if not search.quotes:
            return { "status": "no_match" }
        query_errors = []
        for q in search.quotes:
            ticker = q.get("symbol", "")
            if not ticker:
                continue
            short_name = q.get( "shortname", "" )
            long_name = q.get( "longname", "" )
            matched = ( is_company_match( name, short_name ) or is_company_match( name, long_name ) )
            if not matched:
                continue
            print( f"公司名称匹配: {name} -> {ticker}" )
            try:
                stock = yf.Ticker(ticker)
                info = stock.info
                sector = info.get( "sector", "" )
                currency = ( info.get("currency") or info.get("financialCurrency") or "" )
                # 信息缺失时不能确认是否符合条件
                if not sector or not currency:
                    query_errors.append( f"{ticker}: 行业或货币信息缺失" )
                    continue
                # 非 Healthcare 或非 USD
                if ( sector != "Healthcare" or currency != "USD" ):
                    print( f"排除 {ticker}: " f"Sector={sector}, " f"Currency={currency}" )
                    continue
                fast_info = stock.fast_info
                last_price = fast_info.last_price
                market_cap = fast_info.market_cap
                return { "status": "match", "ticker": ticker, "price": ( round(last_price, 2) if last_price is not None else 0 ), "cap": ( round(market_cap / 1e9, 2) if market_cap is not None else 0 ) }
            except Exception as e:
                print( f"Yahoo Finance 查询失败 " f"[{ticker}]: {e}" )
                query_errors.append( f"{ticker}: {e}" )
        # 候选公司查询失败，保留重试机会
        if query_errors:
            print( f"公司检索结果不确定 [{name}]" )
            return { "status": "error", "reason": "; ".join(query_errors) }
        return { "status": "no_match" }
    except Exception as e:
        print( f"Yahoo Finance 搜索异常 [{name}]: {e}" )
        return { "status": "error", "reason": str(e) }
# ============================================================
# FDA 数据获取
# ============================================================
def _norm_key_field(value):
    """连接键字段归一化：去多余空白、转小写"""
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()
def parse_short_keys(html_content):
    """从 Short 格式结果表解析 {(药物名, 适应症, 日期): cfgridkey}

    Short 格式里每条记录的 Generic Name 是
    javascript:openDetail(XXXXXXX) 链接，括号里的数字就是 cfgridkey。
    Detailed 格式不带这个 key，必须靠 Short 这一路拿。
    """
    soup = BeautifulSoup(html_content, "html.parser")
    result = {}
    for table in soup.find_all("table"):
        header = [c.get_text(" ", strip=True) for c in table.find_all("th")]
        if "Generic Name" not in " ".join(header):
            continue
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 5:
                continue
            link = cells[1].find("a")
            if not link:
                continue
            m = re.search(r"openDetail\((\d+)\)", link.get("href", ""))
            if not m:
                continue
            key = ( _norm_key_field(link.get_text(" ", strip=True)), _norm_key_field(cells[2].get_text(" ", strip=True)), _norm_key_field(cells[3].get_text(" ", strip=True)), )
            result[key] = m.group(1)
    return result
def _fetch_fda_format(session, output_format, payload_base, headers):
    """按指定 Output_Format POST 一次 OOPD_Results.cfm，带重试。

    成功返回 response.content；全部失败返回 None（由调用方决定是
    安静跳过还是降级继续）。
    """
    payload = dict(payload_base)
    payload["Output_Format"] = output_format
    response = None
    last_error = None
    for attempt in range(1, FDA_MAX_RETRIES + 1):
        try:
            print(f"FDA 请求 [{output_format}] 第 {attempt}/{FDA_MAX_RETRIES} 次...")
            response = session.post( FDA_URL, data=payload, headers=headers, timeout=(REQUEST_CONNECT_TIMEOUT, REQUEST_READ_TIMEOUT) )
            if response.status_code in FDA_RETRY_STATUS_CODES:
                raise requests.exceptions.HTTPError( f"FDA HTTP {response.status_code}", response=response )
            response.raise_for_status()
            if not response.content:
                raise RuntimeError("FDA 返回空响应")
            content_type = response.headers.get("Content-Type", "").lower()
            if "html" not in content_type and "text" not in content_type:
                if "excel" in content_type or "msexcel" in content_type:
                    raise RuntimeError( "FDA 返回了 Excel 文件，当前代码只支持 HTML 解析。" )
                raise RuntimeError(f"FDA 返回异常 Content-Type: {content_type}")
            # 检查是否是官方错误页
            if b"Accessdata Error" in response.content or b"currently unavailable" in response.content:
                raise RuntimeError("FDA 返回官方错误页（服务不可用）")
            print( f"FDA 请求 [{output_format}] 成功，HTTP {response.status_code}，" f"响应大小: {len(response.content)} bytes" )
            return response.content
        except ( requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.HTTPError, RuntimeError ) as e:
            last_error = e
            print(f"FDA 请求 [{output_format}] 失败 [{attempt}/{FDA_MAX_RETRIES}]: {e}")
            if attempt >= FDA_MAX_RETRIES:
                break
            delay = FDA_RETRY_DELAYS[min(attempt - 1, len(FDA_RETRY_DELAYS) - 1)]
            print(f"等待 {delay} 秒后重试...")
            time.sleep(delay)
    print(f"FDA [{output_format}] 全部重试失败，最后错误: {last_error}")
    return None
def fetch_fda_records():
    today = date.today()
    start_date = (today - timedelta(days=7)).strftime("%m/%d/%Y")
    end_date = today.strftime("%m/%d/%Y")
    payload_base = { "Product_name": "", "sponsor_name": "", "Designation": "", "Designation_Start_Date": start_date, "Designation_End_Date": end_date, "Search_param": "DESDATE", "Sort_order": "Date_Reverse_Order", "RecordsPerPage": "100", "newSearch": "Run Search" }
    print(f"正在获取 FDA 数据: {start_date} - {end_date}")
    headers = { "User-Agent": ( "Mozilla/5.0 (Windows NT 10.0; Win64; x64) " "AppleWebKit/537.36 (KHTML, like Gecko) " "Chrome/130.0.0.0 Safari/537.36" ), "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.accessdata.fda.gov/scripts/opdlisting/oopd/index.cfm", "Origin": "https://www.accessdata.fda.gov", "Connection": "keep-alive", }
    short_content = None
    detailed_content = None
    with requests.Session() as session:
        # 先访问首页拿 cookie
        try:
            session.get( "https://www.accessdata.fda.gov/scripts/opdlisting/oopd/index.cfm", headers=headers, timeout=(15, 30) )
        except Exception:
            pass
        # Short 格式只为拿 cfgridkey（Detailed 格式里没有这个字段）；
        # 即使这路失败也不影响主流程，只是链接退回搜索页。
        short_content = _fetch_fda_format( session, "Short", payload_base, headers )
        # Detailed 格式拿完整记录（含 Sponsor）
        detailed_content = _fetch_fda_format( session, "Detailed", payload_base, headers )
    if detailed_content is None:
        # 定时任务遇到 FDA 临时 503 时，安静跳过，不让 workflow 失败
        print( f"FDA 数据获取失败，已重试 {FDA_MAX_RETRIES} 次，" "本次跳过扫描，等待下次运行。" )
        return []
    if short_content is None:
        print("Short 格式获取失败，本次记录将没有单条详情页链接。")
        short_keys = {}
    else:
        short_keys = parse_short_keys(short_content)
        print(f"Short 格式拿到 {len(short_keys)} 个 cfgridkey")
    # ==================================================
    # 解析 Detailed 格式（竖排 key-value）
    # ==================================================
    soup = BeautifulSoup(detailed_content, "html.parser")
    table = soup.find("table", class_="resultstable")
    if table is None:
        # 兼容没有 class 的情况，找最大的表格
        tables = soup.find_all("table")
        table = max(tables, key=lambda t: len(t.find_all("tr"))) if tables else None
    if table is None:
        raise RuntimeError( "FDA 页面没有找到数据表格，" "可能是网页结构变化或服务器返回异常页面" )
    rows = table.find_all("tr")
    if not rows:
        raise RuntimeError("FDA 页面数据表格为空")
    # 把竖排 key-value 解析成一条条记录
    parsed_records = []
    current = {}
    def clean_sponsor(raw: str) -> str:
        """从 Sponsor 字段里尽量只保留公司名"""
        if not raw:
            return ""
        # 去掉常见后缀说明
        raw = raw.replace( "The sponsor address listed is the last reported by the sponsor to OOPD.", "" ).strip()
        # 先去掉 "Suite / Building / P.O. Box" 这类地址段，避免门牌号截断后
        # 把 "Building" 这类词留在尾巴上（例：KOUSAI ... Building 1 -> ... Ltd.）
        for sep in [" P.O. Box", " PO Box", " Suite ", " Floor ", " Building "]:
            if sep in raw:
                raw = raw.split(sep)[0].strip()
                break
        # 地址通常以门牌号开头（如 "1 North Waukegan Road"、"60 First Street"、
        # "4942 Dawn Ave."），公司名里一般不会出现独立的纯数字词；
        # 遇到 " 数字 " 就截断，避免地址污染后面的 Yahoo 搜索。
        # 例：AbbVie Inc. 1 North Waukegan Road ... -> AbbVie Inc.
        m = re.search(r"\s\d+\s", raw)
        if m:
            raw = raw[:m.start()].strip()
        # 简单启发式：取第一段看起来像公司名的部分（遇到数字开头的地址就截断）
        # 更稳妥的做法：取到第一个明显的地址特征之前
        # 如果还有很长的地址，按逗号截一段
        parts = raw.split(",")
        if len(parts) > 1 and any(c.isdigit() for c in parts[0]):
            # 第一段就含数字，可能已经是地址，保留原样
            return raw.strip()
        # 否则保留前两段（公司名 + 可能的城市）
        return ",".join(parts[:2]).strip() if len(parts) >= 2 else raw.strip()
    for row in rows:
        cells = [td.get_text(" ", strip=True) for td in row.find_all(["td", "th"])]
        if len(cells) < 2:
            # 空行 → 当前记录结束
            if current:
                # 标准化字段名，方便后面代码复用
                record = { "Generic Name": current.get("Generic Name", ""), "Sponsor Company": clean_sponsor(current.get("Sponsor", "")), "Orphan Designation": current.get("Orphan Designation", ""), "Date Designated": current.get("Date Designated", ""), "Orphan Designation Status": current.get("Orphan Designation Status", ""), "CF Grid Key": "",  # Detailed 列表里没有这个字段
                }
                if record["Orphan Designation"] or record["Sponsor Company"]:
                    parsed_records.append(record)
                current = {}
            continue
        key = cells[0].rstrip(":").strip()
        value = cells[1].strip() if len(cells) > 1 else ""
        # 统一一些可能的变体
        key_map = { "Result Number": "Result Number", "Generic Name": "Generic Name", "Date Designated": "Date Designated", "Orphan Designation": "Orphan Designation", "Orphan Designation Status": "Orphan Designation Status", "FDA Orphan Approval Status": "FDA Orphan Approval Status", "Sponsor": "Sponsor", }
        # 处理可能的特殊空格字符
        key_normalized = key.replace("\xa0", " ").strip()
        mapped = key_map.get(key_normalized, key_normalized)
        current[mapped] = value
    # 处理最后一条记录
    if current:
        record = { "Generic Name": current.get("Generic Name", ""), "Sponsor Company": clean_sponsor(current.get("Sponsor", "")), "Orphan Designation": current.get("Orphan Designation", ""), "Date Designated": current.get("Date Designated", ""), "Orphan Designation Status": current.get("Orphan Designation Status", ""), "CF Grid Key": "", }
        if record["Orphan Designation"] or record["Sponsor Company"]:
            parsed_records.append(record)
    # 把 Short 路的 cfgridkey 按（药物名、适应症、日期）对进记录；
    # 对不上的留空，推送时退回搜索页链接。
    for record in parsed_records:
        join_key = ( _norm_key_field(record.get("Generic Name", "")), _norm_key_field(record.get("Orphan Designation", "")), _norm_key_field(record.get("Date Designated", "")), )
        record["CF Grid Key"] = short_keys.get(join_key, "")
    matched = sum(1 for r in parsed_records if r.get("CF Grid Key"))
    print(f"其中 {matched}/{len(parsed_records)} 条对上了 cfgridkey")
    print(f"FDA 获取完成，解析到 {len(parsed_records)} 条记录")
    return parsed_records
# ============================================================
# 去重数据库
# ============================================================
def load_seen_data():
    if not os.path.exists(DB_FILE):
        return set()
    with open( DB_FILE, "r", encoding="utf-8" ) as f:
        return set( line.strip() for line in f if line.strip() )
def save_seen_data(seen_data):
    """原子写入数据库，避免异常导致文件损坏"""
    directory = os.path.dirname( os.path.abspath(DB_FILE) )
    fd, temp_path = tempfile.mkstemp( dir=directory, prefix="seen_orphan_", suffix=".tmp" )
    try:
        with os.fdopen( fd, "w", encoding="utf-8" ) as f:
            for item in sorted(seen_data):
                f.write(f"{item}\n")
        os.replace( temp_path, DB_FILE )
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise
def get_unique_key(record):
    """生成稳定的 FDA 记录唯一 ID"""
    cfgridkey = record.get("CF Grid Key", "").strip()
    if cfgridkey:
        return cfgridkey
    # Detailed 格式没有 CF Grid Key，用组合键
    return "|".join([ record.get("Sponsor Company", "").strip(), record.get("Orphan Designation", "").strip(), record.get("Date Designated", "").strip(), record.get("Generic Name", "").strip(), ])
def get_legacy_key(record):
    """旧版组合键（改版前去重用的 key）。
    仅用于兼容已存的去重记录，见 run() 里的说明。"""
    return "|".join([ record.get("Sponsor Company", "").strip(), record.get("Orphan Designation", "").strip(), record.get("Date Designated", "").strip(), record.get("Generic Name", "").strip(), ])
# ============================================================
# 主程序
# ============================================================
def run():
    print("=" * 55)
    print("FDA Orphan Drug Scanner")
    print("=" * 55)
    # 1. 加载历史数据库
    seen_data = load_seen_data()
    print( f"已加载历史记录: {len(seen_data)} 条" )
    # 2. 获取 FDA 数据
    parsed_records = fetch_fda_records()
    records_to_send = []
    # 确认成功处理的非上市公司记录
    processed_this_run = set()
    # Yahoo Finance 查询失败的记录数
    retry_count = 0
    # 4. 遍历 FDA 记录
    for rec in parsed_records:
        applicant = rec.get( "Sponsor Company", "N/A" ).strip()
        drug_en = rec.get( "Orphan Designation", "N/A" ).strip()
        date_desig = rec.get( "Date Designated", "N/A" ).strip()
        unique_key = get_unique_key(rec)
        if not unique_key:
            print( "跳过缺少唯一标识的 FDA 记录" )
            continue
        # 兼容旧版去重记录：改版前 CF Grid Key 为空，去重用的是组合键；
        # 现在改用 cfgridkey，旧 key 仍要认，否则 7 天窗口内已推过的
        # 记录（如 12/08 的 $PRME）会重复推送一次。
        if unique_key in seen_data or get_legacy_key(rec) in seen_data:
            continue
        if unique_key in processed_this_run:
            continue
        if not applicant or applicant == "N/A":
            print( f"缺少 Sponsor Company: {unique_key}" )
            continue
        print( f"\n正在处理: {applicant}" )
        # 5. 查询公司
        stock = get_stock_info_smart( applicant )
        time.sleep(0.4)
        # 查询失败：不写入数据库，下次重试
        if stock["status"] == "error":
            retry_count += 1
            print( f"暂不标记，等待下次重试: " f"{applicant}" )
            continue
        # 查询成功但不符合条件
        if stock["status"] == "no_match":
            print( f"未找到符合条件的美股公司: " f"{applicant}" )
            processed_this_run.add( unique_key )
            continue
        # 6. 翻译药物名称（多源轮番，全部失败才返回英文原文）
        drug_cn = translate_text(drug_en)
        # 7. 生成 FDA 公告链接
        cfgridkey = rec.get( "CF Grid Key", "" ).strip()
        if cfgridkey:
            link = ( f"{FDA_DETAIL_URL}" f"?cfgridkey={cfgridkey}" )
        else:
            # Detailed 格式不提供 CF Grid Key，拼不出单条详情页链接；
            # OOPD_Results.cfm 是 POST 页，GET 打开会报 503，退到搜索页。
            link = FDA_SEARCH_URL
        # 8. 保存推送数据
        records_to_send.append({ "date": convert_date_to_chinese( date_desig ), "ticker": stock["ticker"], "applicant": applicant, "drug": drug_cn, "cap": stock["cap"], "price": stock["price"], "link": link, "unique_key": unique_key })
        print( f"捕获符合条件的公司: " f"{stock['ticker']}" )
    # 9. 发送 Telegram
    if records_to_send:
        print( f"\n准备推送 " f"{len(records_to_send)} 条更新" )
        blocks = []
        for idx, item in enumerate( records_to_send, 1 ):
            # HTML 转义
            ticker = html.escape( str(item["ticker"]) )
            applicant = html.escape( str(item["applicant"]) )
            drug = html.escape( str(item["drug"]) )
            date_cn = html.escape( str(item["date"]) )
            cap = html.escape( str(item["cap"]) )
            price = html.escape( str(item["price"]) )
            link = html.escape( str(item["link"]), quote=True )
            block = ( f"{idx}. 📅日期: {date_cn}\n" f"    🏢公司: ${ticker} " f"({applicant})\n" f"    💊适应症: {drug}\n" f"    💰市值: ${cap}B\n" f"    💵股价: ${price}\n" f'    🔗<a href="{link}">' f"点击查看公告</a>" )
            blocks.append(block)
        header = ( f"<b>🧬 FDA孤儿药认证更新 " f"({len(records_to_send)}家上市企业)</b>" )
        footer = "\n\n#FDA #OrphanDrug"
        # 如果发送失败，抛出异常
        # 不会继续更新去重数据库
        send_messages_in_chunks( header, blocks, footer )
        print( f"Telegram 推送完成: " f"{len(records_to_send)} 条更新" )
    else:
        print( "\n本次没有发现符合条件的新记录" )
    # 10. 更新去重数据库
    #
    # 确认不符合条件的记录：写入
    # 符合条件且推送成功的记录：写入
    # 查询失败的记录：不写入，等待下次重试
    updated_seen_data = ( seen_data | processed_this_run )
    for item in records_to_send:
        updated_seen_data.add( item["unique_key"] )
    save_seen_data( updated_seen_data )
    # 11. 运行统计
    print("\n" + "=" * 55)
    print("扫描结束")
    print( f"FDA 原始记录: {len(parsed_records)}" )
    print( f"符合条件的推送: {len(records_to_send)}" )
    print( f"确认不符合条件: {len(processed_this_run)}" )
    print( f"待重试记录: {retry_count}" )
    print( f"当前去重数据库: " f"{len(updated_seen_data)} 条" )
    print("=" * 55)
# ============================================================
# 程序入口
# ============================================================
if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        print( f"\nFDA Scanner 运行异常: {e}" )
        raise
