from __future__ import annotations

import re

SUPPORTED_CURRENCIES: list[str] = [
    "CNY",
    "JPY",
    "USD",
    "EUR",
    "GBP",
    "HKD",
    "TWD",
    "SGD",
    "KRW",
    "THB",
    "AUD",
    "CAD",
    "MYR",
    "CHF",
    "NZD",
    "VND",
    "IDR",
    "AED",
    "TRY",
    "ISK",
    "MOP",
]

DESTINATION_CURRENCY_RULES: list[tuple[tuple[str, ...], str]] = [
    (("日本", "东京", "大阪", "京都", "北海道", "冲绳", "镰仓", "奈良", "富士山", "福冈", "名古屋", "札幌", "japan", "tokyo", "osaka", "kyoto", "hokkaido", "okinawa", "fukuoka", "nagoya", "nara", "kamakura", "sapporo", "fuji"), "JPY"),
    (("香港", "hong kong", "hk"), "HKD"),
    (("澳门", "macau", "macao"), "MOP"),
    (("台湾", "台北", "高雄", "花莲", "taiwan", "taipei"), "TWD"),
    (("中国", "上海", "北京", "广州", "深圳", "成都", "重庆", "杭州", "西安", "云南", "新疆", "西藏", "三亚", "china", "beijing", "shanghai", "chengdu", "guangzhou", "shenzhen"), "CNY"),
    (("英国", "伦敦", "苏格兰", "爱丁堡", "曼彻斯特", "uk", "united kingdom", "britain", "england", "london", "scotland", "edinburgh"), "GBP"),
    (("美国", "纽约", "洛杉矶", "旧金山", "加州", "夏威夷", "西雅图", "拉斯维加斯", "usa", "united states", "america", "new york", "los angeles", "san francisco", "california", "hawaii"), "USD"),
    (("欧洲", "法国", "巴黎", "意大利", "罗马", "米兰", "威尼斯", "德国", "柏林", "慕尼黑", "西班牙", "巴塞罗那", "马德里", "荷兰", "阿姆斯特丹", "希腊", "葡萄牙", "奥地利", "比利时", "europe", "france", "paris", "italy", "rome", "germany", "spain", "netherlands", "greece"), "EUR"),
    (("新加坡", "singapore"), "SGD"),
    (("韩国", "首尔", "釜山", "济州", "北村", "korea", "seoul", "busan", "jeju", "bukchon"), "KRW"),
    (("泰国", "曼谷", "清迈", "普吉", "芭提雅", "thailand", "bangkok", "phuket", "chiang mai"), "THB"),
    (("越南", "河内", "胡志明", "芽庄", "岘港", "富国岛", "vietnam", "hanoi", "saigon", "da nang"), "VND"),
    (("印尼", "巴厘岛", "雅加达", "indonesia", "bali", "jakarta"), "IDR"),
    (("马来西亚", "吉隆坡", "槟城", "沙巴", "malaysia", "kuala lumpur", "penang"), "MYR"),
    (("澳大利亚", "澳洲", "悉尼", "墨尔本", "布里斯班", "australia", "sydney", "melbourne"), "AUD"),
    (("新西兰", "奥克兰", "皇后镇", "new zealand", "auckland", "queenstown"), "NZD"),
    (("加拿大", "温哥华", "多伦多", "班夫", "canada", "vancouver", "toronto", "banff"), "CAD"),
    (("瑞士", "苏黎世", "日内瓦", "因特拉肯", "switzerland", "zurich", "geneva", "interlaken"), "CHF"),
    (("冰岛", "雷克雅未克", "iceland", "reykjavik"), "ISK"),
    (("迪拜", "阿布扎比", "阿联酋", "dubai", "abu dhabi", "uae"), "AED"),
    (("土耳其", "伊斯坦布尔", "卡帕多奇亚", "turkey", "istanbul"), "TRY"),
    (("埃及", "开罗", "egypt", "cairo"), "EGP"),
    (("俄罗斯", "莫斯科", "圣彼得堡", "russia", "moscow"), "RUB"),
    (("墨西哥", "坎昆", "mexico", "cancun"), "MXN"),
    (("菲律宾", "长滩岛", "马尼拉", "philippines", "manila", "boracay"), "PHP"),
    (("挪威", "奥斯陆", "norway", "oslo"), "NOK"),
    (("瑞典", "斯德哥尔摩", "sweden", "stockholm"), "SEK"),
    (("丹麦", "哥本哈根", "denmark", "copenhagen"), "DKK"),
]


def normalize_currency_code(code: str | None, fallback: str | None = None) -> str | None:
    if not code:
        return fallback
    cleaned = code.strip().upper()
    if cleaned == "RMB":
        return "CNY"
    if len(cleaned) == 3 and cleaned.isalpha():
        return cleaned
    return fallback


def _keyword_matches(kw: str, haystack: str) -> bool:
    if kw.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", haystack))
    return kw in haystack


def infer_local_currency(destination: str = "", title: str = "", explicit_local: str | None = None) -> str | None:
    explicit = normalize_currency_code(explicit_local)
    if explicit:
        return explicit
    haystack = f"{destination} {title}".lower()
    for keywords, curr in DESTINATION_CURRENCY_RULES:
        if any(_keyword_matches(kw, haystack) for kw in keywords):
            return curr
    return None


def prioritized_currencies(
    base_currency: str = "CNY",
    destination: str = "",
    title: str = "",
    local_currency: str | None = None,
    used_currencies: list[str] | None = None,
) -> list[str]:
    """Returns `[base_currency, local_currency, ...used_currencies, ...common_currencies]`
    with zero restriction against any valid global 3-letter ISO currency code.
    """
    base = normalize_currency_code(base_currency) or "CNY"
    local = infer_local_currency(destination, title, explicit_local=local_currency)

    ordered: list[str] = [base]
    if local and local not in ordered:
        ordered.append(local)
    for u in used_currencies or []:
        uc = normalize_currency_code(u)
        if uc and uc not in ordered:
            ordered.append(uc)
    for c in SUPPORTED_CURRENCIES:
        if c not in ordered:
            ordered.append(c)
    return ordered


def list_supported_currencies() -> list[str]:
    return list(SUPPORTED_CURRENCIES)


def convert_currency(
    amount: float,
    from_currency: str,
    to_currency: str = "CNY",
    rate: float | None = None,
) -> float | None:
    """Convert `amount` between ISO currencies.
    Returns `None` when converting across distinct currencies without a valid positive FX rate
    (never silently pretends 10,000 JPY == 10,000 CNY).
    """
    src = normalize_currency_code(from_currency) or "CNY"
    dst = normalize_currency_code(to_currency) or "CNY"
    if src == dst:
        return round(amount, 2)
    if rate is not None and rate > 0:
        return round(amount * rate, 2)
    return None
