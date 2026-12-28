# -*- coding: utf-8 -*-
"""
네이버 날씨 비교 페이지를 스크래핑해 계산된 10일 예보를 data.json으로 저장.
GitHub Actions에서 외부 호출과 자체 예약으로 실행한다.

강수확률 통합 방식 (단순 평균 사용 안 함):
  확률 = 4사 중앙값 (극단값에 강건)
  + 확률과 별개로 예보 일치도(Spread 기반, 3:1 소수의견 보정, 2:2 갈림 강등)
"""
import datetime
import json
import math
import re
import time
import urllib.request
from pathlib import Path
from statistics import median

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36")


def http_read(url, data=None, timeout=20, tries=3):
    """일시적 네트워크 오류(SSL 핸드셰이크 타임아웃 등)에 대비해 재시도하며 읽는다."""
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
            return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
        except Exception as exc:
            last = exc
            if attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
    raise last

# 조회할 지역 목록 (첫 번째가 기본 지역). 코드는 weather.naver.com/compare/{코드} 주소의 숫자.
# 지역 추가: 네이버 날씨에서 해당 동네 비교 페이지를 열고 주소 끝 코드를 여기 붙이면 된다.
GEONIP = "14110107"  # 제주특별자치도 제주시 건입동
REGIONS = [
    "09650101",  # 서울 서초구 방배동 — 기본
    "09140125",  # 서울 중구 충무로2가
    "09740108",  # 서울 강동구 성내동
    "09560113",  # 서울 영등포구 당산동3가
    "11237104",  # 인천 부평구 청천동
    "02111132",  # 경기 수원시 장안구 율전동
    "02480101",  # 경기 파주시 금촌동
    "02610112",  # 경기 광주시 역동
    "02360103",  # 경기 남양주시 금곡동
    "11185106",  # 인천 연수구 송도동 — 트리플스트리트·현대아울렛
    "02135105",  # 경기 성남시 분당구 서현동 — 서현역 로데오
    "02285104",  # 경기 고양시 일산동구 장항동 — 라페스타·웨스턴돔
    "02220113",  # 경기 평택시 평택동 — 평택역 로데오
    "09350105",  # 서울 노원구 상계동 — 노원역 문화의거리
    GEONIP,
]

# ==================================================
# 강수확률 통합 설정
# 확률 = 4사 중앙값 (가중평균은 신뢰도 근거가 없어 제거 — 실측 Brier Score가
# 쌓이면 재도입 검토). 3곳 이상 합의 규칙(A/B/C)도 중앙값이 수학적으로 이미
# 보장하므로 제거. 2:2 갈림의 일치도 강등만 유지.
# ==================================================

# 최종 확률 → 문구 / 짧은문구: (상한(미포함), 문구, 짧은문구)
# 확률 문구는 사건 확률만 말한다 — 업체 간 불일치(불확실성)는 일치도 필드가 전담.
RAIN_LABELS = [
    (20, "강수 가능성 매우 낮음", "거의 안 옴"),
    (40, "강수 가능성 낮음", "가능성 낮음"),
    (60, "강수 가능성 보통", "가능성 반반"),
    (80, "강수 가능성 높음", "가능성 높음"),
    (101, "강수 가능성 매우 높음", "강수 유력"),
]

# 예보 일치도: Spread(최고-최저) 상한(포함) → (코드, 문구)
AGREEMENT_BANDS = [
    (20, "HIGH", "예보 일치도 높음"),
    (40, "MEDIUM", "예보 일치도 보통"),
    (60, "LOW", "예보 일치도 낮음"),
    (100, "VERY_LOW", "예보 크게 엇갈림"),
]

# ==================================================
# 평년값: 수도권은 서울(108), 건입동은 제주(184) 관측소 기준
# 갱신할 때마다 기상자료개방포털(data.kma.go.kr)에서 예보 기간(열흘)만 조회한다.
# 조회에 실패하면 평년 비교("평년비교")는 생략된다(페이지에서 카드 숨김).
# ==================================================
STATION_NAMES = {108: "서울", 184: "제주"}


def station_for(code):
    return 184 if code == GEONIP else 108


NORMALS_URL = "https://data.kma.go.kr/climate/average30Years/selectAverage30YearsList.do"
NORMALS_BASE = ("pgmNo=113&menuNo=652&serviceSe=F00101&selectType=1&mddlClssCd=SFC01"
                "&schStnId={station}&startYear=2021&schGubun=3")


def _fetch_normals_span(station, sm, sd, em, ed):
    """(시작월/일 ~ 끝월/일) 구간의 일별 평년값을 조회해 {(월,일): (최저,최고)} 반환."""
    params = (NORMALS_BASE.format(station=station)
              + f"&startMonth={sm}&startDay={sd:02d}&endMonth={em}&endDay={ed:02d}")
    html = http_read(NORMALS_URL, data=params.encode())
    # 다른 지점의 값이 섞이지 않도록 응답에 표시된 관측소를 확인한다.
    table = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [re.sub(r"<[^>]+>|\s+", " ", c).strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        # 형식: [MM-DD, 평균, 최고, 최저, 강수량] (하루짜리 조회는 지점명 열이 끼므로 길이로 구분)
        if len(cells) >= 5 and re.match(r"\d\d-\d\d$", cells[0]):
            name = re.search(r'<th[^>]*scope="row"[^>]*>([^<]+)</th>', row)
            off = 1 if not re.match(r"-?\d", cells[1]) else 0  # 지점명 열이 있으면 건너뜀
            returned = name.group(1).strip() if name else (cells[1] if off else None)
            if returned and returned != STATION_NAMES[station]:
                raise ValueError("평년값 관측소 불일치")
            m, d = int(cells[0][:2]), int(cells[0][3:])
            table[(m, d)] = (float(cells[3 + off]), float(cells[2 + off]))  # (최저, 최고)
    return table


def fetch_daily_normals(station, start_date, end_date):
    """예보 기간의 일별 평년값 조회. 연말→연초로 걸치면 두 번 나눠 합친다."""
    if (start_date.month, start_date.day) <= (end_date.month, end_date.day):
        table = _fetch_normals_span(station, start_date.month, start_date.day,
                                    end_date.month, end_date.day)
    else:
        table = _fetch_normals_span(station, start_date.month, start_date.day, 12, 31)
        table.update(_fetch_normals_span(station, 1, 1, end_date.month, end_date.day))
    # 서버가 구간 요청에도 1년치를 돌려주는 경우가 있어, 필요한 날짜만 골라낸다
    wanted = set()
    cur = start_date
    while cur <= end_date:
        wanted.add((cur.month, cur.day))
        cur += datetime.timedelta(days=1)
    table = {k: v for k, v in table.items() if k in wanted}
    expected = (end_date - start_date).days + 1
    if len(table) < expected - 1:  # 2/29 등 하루 누락은 허용
        raise ValueError("일별 평년값 %d/%d일치만 수신" % (len(table), expected))
    return table


def load_normals(today):
    """관측소마다 한 번만 조회하고 실패한 지점의 평년 비교만 생략한다."""
    by_station = {}
    for station in sorted({station_for(code) for code in REGIONS}):
        try:
            by_station[station] = fetch_daily_normals(station, today, today + datetime.timedelta(days=9))
        except Exception as exc:
            print(f"::warning::{STATION_NAMES[station]} 평년값 조회 실패, 비교 생략 ({exc})")
    return by_station


def normal_temp(normals, date, kind):
    """해당 날짜의 공식 일별 평년값("min"=일최저, "max"=일최고)."""
    pair = normals.get((date.month, date.day))
    if pair is None:
        return None
    return pair[0] if kind == "min" else pair[1]


# 계절감 판정: 평균기온이 구간을 정하고, 날짜가 상승기/하강기(이름)를 정한다.
# 서울 기준 가장 추운 시기(1/20)~가장 더운 시기(8/1)가 상승기 — 반개구간
# [WARMING_START, COOLING_START)로 판정해 경계가 겹치지 않는다.
WARMING_START = (1, 20)
COOLING_START = (8, 2)


def is_warming(d):
    md = (d.month, d.day)
    return WARMING_START <= md < COOLING_START


def season_feel(d, tmin, tmax):
    """그날 기온이 어느 계절처럼 느껴지는지(계절감)를 판정한다.
    "지금이 무슨 계절인가"가 아니다 — 하루치 스냅샷이라 날마다 달라질 수 있고
    UI에서도 "늦여름 날씨"처럼 표기한다. 옷차림 계산에는 쓰지 않는 보조 정보.

    - 평균기온((최저+최고)/2 근사)의 반개구간 [a, b)가 기본 구간을 정하고,
      날짜(상승기/하강기)가 같은 구간의 이름을 가른다.
    - 최저·최고는 극단 구간 override에만 쓴다:
      한여름(평균 ≥25 + 최고 ≥30), 한겨울(평균 ≤0 + 최저 ≤-5).
    """
    if tmin is None or tmax is None:
        return None
    # round: 부동소수점 합산 오차가 경계값(15.0, 20.0 등) 비교를 흔들지 않게 고정
    avg = round((tmin + tmax) / 2, 1)
    warming = is_warming(d)

    # 기본 분류
    if avg >= 20:
        season = "초여름" if warming else "늦여름"
    elif avg >= 15:
        season = "늦봄" if warming else "초가을"
    elif avg >= 10:
        season = "봄" if warming else "가을"
    elif avg >= 5:
        season = "초봄" if warming else "늦가을"
    else:
        season = "늦겨울" if warming else "초겨울"

    # 극단 구간 override
    if avg >= 25 and tmax >= 30:
        season = "한여름"
    elif avg <= 0 and tmin <= -5:
        season = "한겨울"

    return season


# 기온(℃) 구간별 옷차림표: (하한, 상한(미포함), 외투, 상의)
CLOTHES_BANDS = [
    (28, None, [], ["민소매", "반팔 티셔츠"]),
    (23, 28, [], ["반팔 티셔츠", "얇은 셔츠", "얇은 긴팔 티셔츠"]),
    (20, 23, ["얇은 가디건"], ["긴팔 티셔츠", "셔츠", "블라우스", "후드티"]),
    (17, 20, ["얇은 니트", "얇은 가디건", "얇은 재킷", "바람막이"], ["후드티", "스웨트셔츠(맨투맨)"]),
    (12, 17, ["재킷", "가디건", "야상"], ["스웨트셔츠(맨투맨)", "셔츠", "기모 후드티"]),
    (9, 12, ["재킷", "점퍼", "트렌치 코트"], ["니트", "기모 맨투맨"]),
    (5, 9, ["울 코트", "경량 패딩"], ["니트", "기모 후드티"]),
    (0, 5, ["패딩", "두꺼운 코트"], ["두꺼운 니트", "기모 맨투맨"]),
    (-5, 0, ["두꺼운 패딩"], ["발열 내의 + 니트"]),
    (None, -5, ["방한 패딩"], ["발열 내의 + 플리스"]),
]


def number(value, lo, hi):
    """문자열, 결측 기호, 범위 밖 값은 수집 경계에서 정리한다."""
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if lo <= value <= hi else None


def precipitation_type(texts):
    """공급자가 명시한 현상만 모은다. 기온으로 비·눈을 추론하지 않는다."""
    kinds = set()
    for text in texts:
        text = text or ""
        if "진눈깨비" in text:
            kinds.add("진눈깨비")
            text = text.replace("진눈깨비", "")
        if "눈" in text or "폭설" in text or "강설" in text:
            kinds.add("눈")
        if "비" in text or "소나기" in text:
            kinds.add("비")
    if len(kinds) == 1:
        return next(iter(kinds))
    return "비·눈" if kinds else "강수"


def rain_summary(probs, texts=None, period="시간별"):
    """서비스별 강수확률 dict {서비스: 0~100} → 통합 강수 정보 dict.
    확률 = 중앙값(4개면 가운데 두 값 평균). 일치도는 별도 축."""
    vals = {k: p for k, v in probs.items() if (p := number(v, 0, 100)) is not None}
    if not vals:
        return None
    arr = list(vals.values())
    n = len(arr)

    center = median(arr)
    final = round(center)

    label = short = None
    for hi, lb, sh in RAIN_LABELS:
        if final < hi:
            label, short = lb, sh
            break

    # 일치도: Spread(최고-최저)는 극단값 하나에 휘둘리는 지표라 그대로 쓰지 않는다.
    # 3개가 20%p 이내로 뭉쳐 있고 하나만 40%p 이상 튀면 "3:1 소수의견"으로 보고
    # 소수 의견을 별도로 표시한다.
    minority = False
    spread = max(arr) - min(arr)
    if n == 4:
        outlier_key = max(vals, key=lambda k: abs(vals[k] - center))
        trio = sorted(v for k, v in vals.items() if k != outlier_key)
        trio_spread = trio[-1] - trio[0]
        if trio_spread <= 20 and abs(vals[outlier_key] - trio[1]) >= 40:
            minority = True

    agr_code = agr_text = None
    for hi, code, text in AGREEMENT_BANDS:
        if spread <= hi:
            agr_code, agr_text = code, text
            break

    # 2:2 완전 갈림 → 확률은 그대로, 일치도만 최하로 (불확실성≠확률)
    low20 = sum(1 for v in arr if v <= 20)
    high60 = sum(1 for v in arr if v >= 60)
    if n == 4 and high60 == 2 and low20 == 2:
        agr_code, agr_text = "VERY_LOW", "예보 크게 엇갈림"

    if n == 1:
        agr_code, agr_text = "INSUFFICIENT", "비교 자료 부족"
    elif minority:
        agr_code, agr_text = "MINORITY", "소수 의견 있음"

    kind = precipitation_type((texts or {}).get(k) for k in vals)
    if final >= 60:
        short = kind + (" 유력" if final >= 80 else " 가능성 높음")
    elif kind != "강수" and final >= 20:
        short = kind + (" 가능성 낮음" if final < 40 else " 가능성 보통")
    return {"확률": final, "문구": label.replace("강수", kind), "짧은문구": short,
            "형태": kind, "범위": period, "제공사별": vals,
            "일치도": agr_code, "일치도문구": agr_text}


def avg_drop(values):
    """4사일 때 가운데 두 값의 평균. 2사만 있으면 두 값의 평균."""
    vals = [t for v in values if (t := number(v, -90, 65)) is not None]
    return round(median(vals), 1) if vals else None


def clothes_at(temp):
    if temp is None:
        return [], []
    for lo, hi, outer, top in CLOTHES_BANDS:
        if (lo is None or temp >= lo) and (hi is None or temp < hi):
            return list(outer), list(top)
    return [], []


# 옷차림 기준온도(오전 9시 / 오후 1시 / 오후 7시) 우선순위:
#   ① 그날의 실제 시간별 예보값(보통 오늘~모레 제공)
#   ② 기준일의 "일교차 대비 비율"을 먼 날짜에 전달 (절대 차이가 아니라 비율 —
#      일교차가 다른 날짜에 절대 차이를 더하면 최고기온을 넘는 등 불안정하므로)
#   ③ 예비 공식(아래 일출 기반)
AM_HOUR = 9        # 오전 기준 시각
PM_HOUR = 13       # 오후 기준 시각
EV_HOUR = 19       # 저녁 기준 시각 (차이는 최고기온 대비: 19시 온도 − 최고)

# --- 아래는 시간별 예보를 구하지 못했을 때의 예비(일출 기반) 공식 ---
#   AM_RATIO = (9시 - 일출) / (15시 - 일출)   ← 15시 = 대략적인 일최고기온 도달 시각(thermal lag)
# 한여름(일출 5시대) ≈ 0.39, 한겨울(일출 7시대 후반) ≈ 0.20으로 계절이 자연스럽게 반영된다.
PEAK_HOUR = 15     # 일최고기온 도달 가정 시각
AM_RATIO_MIN = 0.20
AM_RATIO_MAX = 0.40
PM_RATIO = 0.85    # 오후 1시: 최고기온에 상당히 근접 (고정)
EV_RATIO = 0.40    # 오후 7시: 최고에서 내려와 최저~최고의 40% 지점쯤 (예비 공식용)


def sunrise_hour(lat, lon, date, tz=9):
    """NOAA 근사식으로 일출 시각(현지시간, 시 단위 float)을 계산. 오차 수 분 이내."""
    n = date.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat_r = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(lat_r) * math.cos(decl))
              - math.tan(lat_r) * math.tan(decl))
    cos_ha = max(-1.0, min(1.0, cos_ha))
    ha = math.degrees(math.acos(cos_ha))
    minutes_utc = 720 - 4 * (lon + ha) - eqtime
    return (minutes_utc / 60 + tz) % 24


def am_ratio_for(lat, lon, date):
    """일출 기반 오전 비율: (9시 - 일출) / (15시 - 일출), 0.20~0.40으로 제한."""
    rise = sunrise_hour(lat, lon, date)
    ratio = (AM_HOUR - rise) / (PEAK_HOUR - rise)
    return max(AM_RATIO_MIN, min(AM_RATIO_MAX, ratio)), rise


def snap_half(value):
    """표시용 0.5 단위 스냅: 소수 첫째 자리가 5 미만이면 내림, 5면 .5 유지, 5 초과면 올림."""
    scaled = int(round(value * 10))
    whole, digit = divmod(scaled, 10)
    if digit < 5:
        return whole
    if digit == 5:
        return whole + 0.5
    return whole + 1


def ref_temp(tmin, tmax, ratio):
    """(예비 공식) 기준온도 추정: 최저 + 일교차 × 비율."""
    if tmin is None or tmax is None:
        return tmin
    return snap_half(tmin + (tmax - tmin) * ratio)


SLOTS = (("오전", AM_HOUR, 0.15, 0.50), ("오후", PM_HOUR, 0.60, 1.00),
         ("저녁", EV_HOUR, 0.10, 0.80))


def parse_forecasts(html, code):
    marker = re.search(r"\bvar\s+blockApiResult\s*=\s*", html)
    if not marker:
        raise ValueError("네이버 예보 데이터를 찾을 수 없습니다")
    data, _ = json.JSONDecoder().raw_decode(html, marker.end())
    cr = data["results"]["choiceResult"]
    region = cr["selectedRegion~~1"]["naverRegion"]
    if str(region.get("naverRgnCd", code)) != code:
        raise ValueError("요청한 지역과 응답 지역이 다릅니다")
    weekly = cr["compareWeeklyFcast~~1"]["domesticWeeklyListMap"]
    hourly = (cr.get("compareHourlyFcast~~1") or {}).get("domesticHourlyListMap") or {}
    by_date, by_hour = {}, {}
    for provider, items in weekly.items():
        for item in items or []:
            by_date.setdefault(item["aplYmd"], {})[provider] = item
    for provider, items in hourly.items():
        for item in items or []:
            try:
                hour = int(item.get("aplTm"))
            except (TypeError, ValueError):
                continue
            by_hour.setdefault((item.get("aplYmd"), hour), {})[provider] = item
    return region, by_date, by_hour


def combine_rain(items, prefix=""):
    prob_key = prefix + "RainProb" if prefix else "rainProb"
    text_key = prefix + "WetrTxt" if prefix else "wetrTxt"
    return rain_summary({k: v.get(prob_key) for k, v in items.items()},
                        {k: v.get(text_key) for k, v in items.items()},
                        {"am": "오전", "pm": "오후", "": "시간별"}[prefix])


def make_slot(hourly, weekly, prefix, tmin, tmax, ratio, fallback):
    actual = avg_drop(row.get("tmpr") for row in hourly.values())
    if actual is not None:
        temp, source = snap_half(actual), "시간별"
    elif ratio is not None:
        temp, source = ref_temp(tmin, tmax, ratio), "비율 추정"
    else:
        temp, source = ref_temp(tmin, tmax, fallback), "공식 추정"
    return {"기준온도": temp, "온도산출방식": source,
            "강수": combine_rain(hourly) or combine_rain(weekly, prefix)}


def build_region(html, code, now, normals, previous=None):
    region, by_date, by_hour = parse_forecasts(html, code)
    name = " ".join(filter(None, (region.get(k) for k in ("lareaNm", "mareaNm", "sareaNm"))))
    lat, lon = region.get("latitude") or 37.5665, region.get("longitude") or 126.978
    dates = [now.date() + datetime.timedelta(days=i) for i in range(10)]
    old_days = {d["날짜"]: d for d in (previous or {}).get("일자별", [])}
    ranges = {}
    for date in dates:
        rows = by_date.get(date.strftime("%Y%m%d"), {}).values()
        low = avg_drop(row.get("minTmpr") for row in rows)
        high = avg_drop(row.get("maxTmpr") for row in rows)
        if low is None or high is None or high < low:
            raise ValueError(f"{date} 최저·최고기온 누락 또는 역전")
        ranges[date] = (low, high)

    ratios = {}
    for slot, hour, lo, hi in SLOTS:
        basis = dates[0] if now.hour < hour else dates[1]
        low, high = ranges[basis]
        rows = by_hour.get((basis.strftime("%Y%m%d"), hour), {})
        t = avg_drop(row.get("tmpr") for row in rows.values())
        if t is not None and high - low >= 2:
            ratios[slot] = min(max((t - low) / (high - low), lo), hi)

    days = []
    for date in dates:
        key = date.strftime("%Y%m%d")
        low, high = ranges[date]
        am_ratio, rise = am_ratio_for(lat, lon, date)
        defaults = {"오전": am_ratio, "오후": PM_RATIO, "저녁": EV_RATIO}
        day = {"날짜": date.isoformat(), "요일": "월화수목금토일"[date.weekday()],
               "계절": season_feel(date, low, high),
               "일출": "%02d:%02d" % (int(rise), int(rise % 1 * 60)),
               "최저온도": low, "최고온도": high}
        for slot, hour, _, _ in SLOTS:
            if date == now.date() and hour < now.hour:
                # 지난 시각을 다음 날 비율이나 반일 확률로 다시 만들지 않는다.
                saved = old_days.get(date.isoformat(), {}).get(slot) or {}
                day[slot] = {**saved, "지난시각": True}
                # 기존 파일의 '비 유력'은 형태 근거 없이 만들어진 문구다.
                prior = saved.get("강수")
                if prior and "형태" not in prior:
                    day[slot]["강수"] = {**prior, "문구": "강수 형태 미확인",
                                       "짧은문구": "강수", "형태": "강수"}
                continue
            day[slot] = make_slot(by_hour.get((key, hour), {}), by_date[key],
                                  "am" if slot == "오전" else "pm", low, high,
                                  ratios.get(slot), defaults[slot])
        temps = [day[k]["기준온도"] for k, *_ in SLOTS if day[k].get("기준온도") is not None]
        day["옷차림"] = ({"외투": clothes_at(min(temps))[0], "상의": clothes_at(max(temps))[1]}
                       if temps else None)
        days.append(day)

    result = {"지역코드": code, "지역명": name or code,
              "제공사": sorted({p for rows in by_date.values() for p in rows}),
              "일자별": days, "평년비교": compare_normals(days, normals, station_for(code)),
              "업데이트": timestamp(now)}
    add_yesterday(result, previous or {}, now.date())
    return result


def compare_normals(days, normals, station):
    # 열흘 요약: 예보 열흘의 최저/최고 평균 vs 같은 기간 평년(1991~2020)의 최저/최고 평균
    compare = None
    if normals:
        f_min, f_max, n_min, n_max = [], [], [], []
        for d in days:
            y, m, dd = (int(x) for x in d["날짜"].split("-"))
            date = datetime.date(y, m, dd)
            nmin = normal_temp(normals, date, "min")
            nmax = normal_temp(normals, date, "max")
            if d["최저온도"] is not None and nmin is not None:
                f_min.append(d["최저온도"])
                n_min.append(nmin)
            if d["최고온도"] is not None and nmax is not None:
                f_max.append(d["최고온도"])
                n_max.append(nmax)
        if f_min and f_max:
            avg = lambda v: round(sum(v) / len(v), 1)
            compare = {"예보최저평균": avg(f_min), "평년최저평균": avg(n_min),
                       "최저차": round(avg(f_min) - avg(n_min), 1),
                       "예보최고평균": avg(f_max), "평년최고평균": avg(n_max),
                       "최고차": round(avg(f_max) - avg(n_max), 1),
                       "관측소": STATION_NAMES[station]}

    return compare


def add_yesterday(region, previous, today):
    yesterday = (today - datetime.timedelta(days=1)).isoformat()
    old = next((d for d in previous.get("일자별", []) if d["날짜"] == yesterday), None)
    kept = previous.get("어제") or {}
    if old and old.get("최저온도") is not None and old.get("최고온도") is not None:
        kept = {"날짜": yesterday, "최저": old["최저온도"], "최고": old["최고온도"]}
    region["어제"] = kept if kept.get("날짜") == yesterday else None
    region["어제비교"] = None
    if region["어제"]:
        current = region["일자별"][0]
        region["어제비교"] = {"날짜": today.isoformat(),
                           "어제최저": kept["최저"], "어제최고": kept["최고"],
                           "최저차": round(current["최저온도"] - kept["최저"], 1),
                           "최고차": round(current["최고온도"] - kept["최고"], 1)}


def timestamp(now):
    return now.strftime("%Y-%m-%d %H:%M KST")


def collect(now, normals_by_station, previous):
    regions = {}
    success = 0
    for code in REGIONS:
        old = previous.get("지역들", {}).get(code)
        try:
            html = http_read("https://weather.naver.com/compare/" + code, timeout=15)
            normals = (normals_by_station or {}).get(station_for(code))
            regions[code] = build_region(html, code, now, normals, old)
            success += 1
            print("수집:", regions[code]["지역명"])
        except Exception as exc:
            print(f"::warning::지역 {code} 갱신 실패 ({exc})")
            if old:
                regions[code] = {**old, "갱신실패": True,
                                 "업데이트": old.get("업데이트") or previous.get("업데이트")}
        time.sleep(1)
    if not success:
        raise RuntimeError("모든 지역의 수집 실패. 기존 파일을 유지합니다.")
    default = REGIONS[0] if REGIONS[0] in regions else next(iter(regions))
    return {"기본지역": default, "지역들": regions, "업데이트": timestamp(now)}


def main():
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    path = Path("data.json")
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = collect(now, load_normals(now.date()), previous)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf-8")
    temp.replace(path)


if __name__ == "__main__":
    main()
