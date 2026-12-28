import datetime as dt
import json
import unittest
from unittest.mock import patch

import update_weather as weather


NOW = dt.datetime(2026, 12, 27, 17)
CODE = weather.REGIONS[0]


def page(length=10, code=CODE):
    days = [{"aplYmd": (NOW + dt.timedelta(days=i)).strftime("%Y%m%d"),
             "minTmpr": -10, "maxTmpr": 2,
             "amRainProb": 10, "pmRainProb": 80, "pmWetrTxt": "흐리고 가끔 눈"}
            for i in range(length)]
    hourly = [{"aplYmd": "20261227", "aplTm": "19", "tmpr": -2,
               "rainProb": "65", "wetrTxt": "눈"}]
    result = {
        "selectedRegion~~1": {"naverRegion": {"naverRgnCd": code, "sareaNm": "건입동" if code == weather.GEONIP else "방배동"}},
        "compareWeeklyFcast~~1": {"domesticWeeklyListMap": {"KMA": days}},
        "compareHourlyFcast~~1": {"domesticHourlyListMap": {"KMA": hourly}},
    }
    return "var blockApiResult = " + json.dumps({"results": {"choiceResult": result}})


class ForecastTest(unittest.TestCase):
    def test_temperature_counts(self):
        for values, expected in [([], None), ([1], 1), ([4, 12, None], 8),
                                 ([2, 3, 11], 3), ([2, 4, 11, 19], 7.5),
                                 (["-", "3", float("nan"), 1000], 3)]:
            self.assertEqual(weather.avg_drop(values), expected)

    def test_missing_and_single(self):
        self.assertIsNone(weather.rain_summary({"KMA": "-", "TWC": 101}))
        result = weather.rain_summary({"KMA": "0", "TWC": None})
        self.assertEqual(result["확률"], 0)
        self.assertEqual(result["일치도"], "INSUFFICIENT")

    def test_agreement(self):
        for probs, expected in [([0, 0, 0, 90], "MINORITY"),
                                ([20, 20, 60, 60], "VERY_LOW"),
                                ([40, 50, 50, 60], "HIGH")]:
            self.assertEqual(weather.rain_summary(dict(enumerate(probs)))["일치도"], expected)

    def test_types(self):
        for texts, kind in [(["흐림", None], "강수"), (["진눈깨비"], "진눈깨비"),
                            (["눈", "비"], "비·눈"), (["소나기"], "비"), (["소낙눈"], "눈")]:
            self.assertEqual(weather.precipitation_type(texts), kind)

    def test_hourly_and_fallback(self):
        days = weather.build_region(page(), CODE, NOW, None)["일자별"]
        self.assertEqual(days[-1]["날짜"], "2027-01-05")
        self.assertEqual(days[0]["저녁"]["기준온도"], -2)
        self.assertEqual(days[0]["저녁"]["강수"]["확률"], 65)
        self.assertEqual(days[0]["저녁"]["강수"]["범위"], "시간별")
        self.assertEqual(days[1]["저녁"]["강수"]["범위"], "오후")
        self.assertEqual(days[1]["저녁"]["강수"]["형태"], "눈")
        self.assertTrue(days[1]["저녁"]["온도산출방식"].endswith("추정"))
        self.assertNotIn("기준온도", days[0]["오전"])

    def test_preserve_past(self):
        earlier = weather.build_region(page(), CODE, NOW, None)
        later = weather.build_region(page(), CODE, NOW.replace(hour=21), None, earlier)
        evening = later["일자별"][0]["저녁"]
        self.assertTrue(evening["지난시각"])
        self.assertEqual(evening["기준온도"], -2)
        self.assertEqual(evening["강수"]["확률"], 65)

    def test_yesterday_kept_only_for_correct_day(self):
        old = {"어제": {"날짜": "2026-12-26", "최저": -12, "최고": 0}}
        self.assertEqual(weather.build_region(page(), CODE, NOW, None, old)["어제비교"]["최저차"], 2)
        old["어제"]["날짜"] = "2026-12-25"
        self.assertIsNone(weather.build_region(page(), CODE, NOW, None, old)["어제비교"])

    def test_winter_clothes(self):
        for t in (-15, -5, 0, 5, 9, 11.5):
            outer, top = weather.clothes_at(t)
            self.assertTrue(outer and top)

    def test_bad_source(self):
        for html in ["error", page(9)]:
            with self.assertRaises(ValueError):
                weather.build_region(html, CODE, NOW, None)
        with self.assertRaises(ValueError):
            weather.build_region(page(), "wrong", NOW, None)

    def test_independent_failures(self):
        old = {"업데이트": "2026-12-26 17:00 KST", "지역들": {"bad": {"지역명": "이전"}}}
        with patch.object(weather, "REGIONS", [CODE, "bad"]), patch.object(weather.time, "sleep"), \
                patch.object(weather, "http_read", side_effect=[page(), OSError(), "", ""]), \
                patch("builtins.print"):
            data = weather.collect(NOW, None, old)
            self.assertTrue(data["지역들"]["bad"]["갱신실패"])
            self.assertEqual(data["지역들"]["bad"]["업데이트"], old["업데이트"])
            self.assertEqual(len(data["지역들"][CODE]["일자별"]), 10)
            with self.assertRaises(RuntimeError):
                weather.collect(NOW, None, old)

    def test_geonip_uses_jeju_normals(self):
        self.assertEqual(weather.REGIONS[0], "09650101")
        self.assertEqual(weather.REGIONS.count("14110107"), 1)
        self.assertEqual(weather.station_for("14110107"), 184)
        for code in weather.REGIONS:
            if code != "14110107":
                self.assertEqual(weather.station_for(code), 108)
        normals = {108: {(12, 27): (-5, 2)}, 184: {(12, 27): (4, 9)}}
        with patch.object(weather, "REGIONS", [CODE, weather.GEONIP]), \
                patch.object(weather, "http_read", side_effect=[page(), page(code=weather.GEONIP)]), \
                patch.object(weather.time, "sleep"):
            regions = weather.collect(NOW, normals, {})["지역들"]
        self.assertEqual(regions[CODE]["평년비교"]["관측소"], "서울")
        jeju = regions[weather.GEONIP]["평년비교"]
        self.assertEqual(jeju["관측소"], "제주")
        self.assertEqual(jeju["평년최저평균"], 4)

    def test_station_failure_does_not_override_other_normals(self):
        seoul = {(12, 27): (-5, 2)}
        with patch.object(weather, "fetch_daily_normals", side_effect=[seoul, OSError()]) as fetch, \
                patch("builtins.print"):
            self.assertEqual(weather.load_normals(NOW.date()), {108: seoul})
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [108, 184])

    def test_jeju_station_in_both_years(self):
        row = '<tr><td>{}</td><th scope="row">제주</th><td>7</td><td>9</td><td>4</td><td>1</td></tr>'
        with patch.object(weather, "http_read", side_effect=[row.format("12-31"), row.format("01-01")]) as read:
            result = weather.fetch_daily_normals(184, dt.date(2026, 12, 31), dt.date(2027, 1, 1))
        self.assertEqual(result, {(12, 31): (4, 9), (1, 1): (4, 9)})
        for call in read.call_args_list:
            self.assertIn(b"&schStnId=184&", call.kwargs["data"])

    def test_wrong_station_is_rejected(self):
        row = '<tr><td>01-01</td><th scope="row">서울</th><td>0</td><td>2</td><td>-5</td><td>0</td></tr>'
        with patch.object(weather, "http_read", return_value=row), self.assertRaises(ValueError):
            weather._fetch_normals_span(184, 1, 1, 1, 1)
