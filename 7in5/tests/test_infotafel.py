"""Tests ohne Netzwerk: python -m pytest tests  (oder: python -m unittest discover tests)"""
import json
import threading
import unittest
import urllib.request
from datetime import date, datetime, timedelta
from http.server import ThreadingHTTPServer
from zoneinfo import ZoneInfo

from infotafel import config as config_mod
from infotafel import schedule
from infotafel.app import make_frame
from infotafel.config import VIEWS
from infotafel.demo import demo_config, demo_values
from infotafel.server import Server, make_handler
from infotafel.sources import StaticData
from infotafel.sources.info import (bavarian_holidays, easter, parse_chart, parse_feed,
                                    parse_openholidays, upcoming_birthdays)
from infotafel.sources.mobility import (filter_departures, parse_autobahn, parse_efa, parse_route,
                                        parse_stations, parse_vgn)
from infotafel.sources.weather import moon, parse_alerts, parse_pollen

TZ = ZoneInfo("Europe/Berlin")


def at(*args):
    return datetime(*args, tzinfo=TZ)


def cfg_with(**schedule_overrides):
    cfg = demo_config()
    cfg["schedule"].update(schedule_overrides)
    return config_mod.validate(cfg)


class ScheduleTest(unittest.TestCase):
    def test_rotation_and_sleep(self):
        cfg = cfg_with(interval_minutes=5)
        p = schedule.plan(cfg, at(2026, 10, 30, 10, 2, 0))
        self.assertIn(p.view, VIEWS)
        self.assertEqual(p.sleep_seconds, 3 * 60 + schedule.MARGIN_SECONDS)
        views = {schedule.plan(cfg, at(2026, 10, 30, 10, 0) + timedelta(minutes=5 * i)).view for i in range(4)}
        self.assertEqual(views, set(VIEWS))

    def test_night(self):
        cfg = cfg_with()
        p = schedule.plan(cfg, at(2026, 10, 30, 23, 10))
        self.assertTrue(p.night)
        self.assertEqual(p.view, "termine")
        self.assertEqual(p.sleep_seconds, 30 * 60 + schedule.MARGIN_SECONDS)
        # kurz vor Mitternacht: Wecken zum Datumswechsel
        p = schedule.plan(cfg, at(2026, 10, 30, 23, 50))
        self.assertEqual(p.sleep_seconds, 10 * 60 + schedule.MARGIN_SECONDS)
        # morgens 05:50: bis 06:00
        p = schedule.plan(cfg, at(2026, 10, 31, 5, 50))
        self.assertEqual(p.sleep_seconds, 10 * 60 + schedule.MARGIN_SECONDS)
        self.assertFalse(schedule.plan(cfg, at(2026, 10, 31, 6, 0)).night)
        self.assertEqual(schedule.plan(cfg, at(2026, 10, 30, 23, 10), night_warning=True).view, "wetter")

    def test_rule(self):
        cfg = cfg_with(rules=[{"name": "morgens", "days": ["mo", "di", "mi", "do", "fr"],
                               "from": "06:30", "to": "08:30", "views": ["unterwegs"], "interval_minutes": 3}])
        p = schedule.plan(cfg, at(2026, 10, 30, 7, 0))   # Freitag
        self.assertEqual((p.view, p.mode), ("unterwegs", "morgens"))
        p = schedule.plan(cfg, at(2026, 10, 31, 7, 0))   # Samstag
        self.assertEqual(p.mode, "standard")
        # Regelende begrenzt den Schlaf
        p = schedule.plan(cfg, at(2026, 10, 30, 8, 29))
        self.assertLessEqual(p.sleep_seconds, schedule.MIN_SLEEP + schedule.MARGIN_SECONDS)

    def test_min_interval(self):
        cfg = cfg_with(interval_minutes=1)
        self.assertEqual(cfg["schedule"]["interval_minutes"], config_mod.MIN_INTERVAL_MINUTES)


class ConfigTest(unittest.TestCase):
    def test_env_expansion(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(f"{d}/config.toml", "w") as f:
                f.write('[fuel]\napi_key = "${TEST_TK_KEY}"\n')
            with open(f"{d}/.env", "w") as f:
                f.write('TEST_TK_KEY="abc-123"\n')
            os.environ.pop("TEST_TK_KEY", None)
            cfg = config_mod.load(f"{d}/config.toml")
            self.assertEqual(cfg["fuel"]["api_key"], "abc-123")

    def test_unknown_key(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write("[fuel]\napikey = 1\n")
        with self.assertRaises(ValueError):
            config_mod.load(f.name)

    def test_example_config_loads(self):
        from pathlib import Path
        cfg = config_mod.load(Path(__file__).parent.parent / "config.example.toml")
        self.assertEqual(cfg["location_name"], "Herzogenaurach")


class HolidayTest(unittest.TestCase):
    def test_easter(self):
        self.assertEqual(easter(2026), date(2026, 4, 5))
        self.assertEqual(easter(2027), date(2027, 3, 28))

    def test_bavaria(self):
        days = {h.name: h.day for h in bavarian_holidays(2026, demo_config())}
        self.assertEqual(days["Buß- und Bettag"], date(2026, 11, 18))
        self.assertEqual(days["Fronleichnam"], date(2026, 6, 4))
        self.assertEqual(days["Christi Himmelfahrt"], date(2026, 5, 14))
        self.assertIn("Mariä Himmelfahrt", days)

    def test_birthdays(self):
        cfg = demo_config()
        cfg["birthdays"] = [{"name": "Mama", "date": "1994-10-29"}, {"name": "X", "date": "29.02."}]
        b = upcoming_birthdays(cfg, date(2026, 10, 26))
        self.assertEqual((b[0].name, b[0].day, b[0].age), ("Mama", date(2026, 10, 29), 32))
        self.assertEqual(b[1].day, date(2027, 2, 28))

    def test_openholidays(self):
        d = [{"startDate": "2026-11-02", "endDate": "2026-11-06",
              "name": [{"language": "DE", "text": "Herbstferien"}]}]
        v = parse_openholidays(d)[0]
        self.assertEqual((v.name, v.start, v.end), ("Herbstferien", date(2026, 11, 2), date(2026, 11, 6)))


class ParserTest(unittest.TestCase):
    def test_vgn(self):
        d = {"Abfahrten": [
            {"Linienname": "200", "Richtungstext": "Erlangen Hbf", "Richtung": "Richtung1",
             "AbfahrtszeitSoll": "2026-10-30T07:40:00+01:00", "AbfahrtszeitIst": "2026-10-30T07:42:00+01:00",
             "Prognose": True, "Produkt": "Bus"},
            {"Linienname": "247", "Richtungstext": "Höchstadt", "AbfahrtszeitSoll": "2026-10-30T07:45:00+01:00",
             "AbfahrtszeitIst": "2026-10-30T07:45:00+01:00", "Prognose": False},
        ]}
        deps = parse_vgn(d, TZ)
        self.assertEqual(deps[0].delay_minutes, 2)
        self.assertIsNone(deps[1].realtime)
        cfg = demo_config()
        f = filter_departures(deps, cfg, at(2026, 10, 30, 7, 30))
        self.assertEqual([x.line for x in f], ["200"])

    def test_efa(self):
        d = {"stopEvents": [
            {"departureTimePlanned": "2026-11-07T06:51:00Z",
             "transportation": {"number": "274", "name": "Regionalbus 274",
                                "destination": {"name": "Herzo - Base Uhrzeigersinn"}}},
            {"departureTimePlanned": "2026-11-07T07:39:00Z", "departureTimeEstimated": "2026-11-07T07:42:00Z",
             "transportation": {"number": "246",
                                "destination": {"name": "Dechsendorf Grünauweg                    113"}}},
            {"departureTimePlanned": "2026-11-07T08:22:00Z", "realtimeStatus": ["TRIP_CANCELLED"],
             "transportation": {"number": "246", "destination": {"name": "Herzogenaurach a. d. Schütt   112"}}},
        ]}
        deps = parse_efa(d, TZ)
        self.assertEqual([x.line for x in deps], ["274", "246", "246"])
        self.assertEqual((deps[0].planned.hour, deps[0].realtime), (7, None))
        self.assertEqual((deps[1].direction, deps[1].delay_minutes), ("Dechsendorf Grünauweg", 3))
        self.assertEqual((deps[2].direction, deps[2].cancelled), ("Herzogenaurach a. d. Schütt", True))

    def test_clean_title(self):
        from infotafel.sources.info import clean_title
        self.assertEqual(clean_title("Restmülltonne / Biotonne / Restmüllcontainer , Mi"),
                         "Restmülltonne / Biotonne / Restmüllcontainer")
        self.assertEqual(clean_title("Treffen mit Mila"), "Treffen mit Mila")

    def test_yahoo_urllib_fallback(self):
        import io
        import urllib.error
        from unittest import mock
        from infotafel.sources import info
        calls = []

        def fake(url, params=None, **kw):
            calls.append(url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO())
            return {"ok": True}
        with mock.patch.object(info, "get_json", fake), mock.patch.object(info.time, "sleep"), \
                mock.patch.object(info.shutil, "which", return_value=None):
            self.assertEqual(info._yahoo_chart("^GDAXI"), {"ok": True})
        self.assertIn("query2", calls[1])
        self.assertIn("%5EGDAXI", calls[0])

    def test_yahoo_curl(self):
        import subprocess
        from unittest import mock
        from infotafel.sources import info
        done = subprocess.CompletedProcess([], 0, stdout=b'{"chart": 1}', stderr=b"")
        with mock.patch.object(info.shutil, "which", return_value="/usr/bin/curl"), \
                mock.patch.object(info.subprocess, "run", return_value=done) as run:
            self.assertEqual(info._yahoo_chart("BZ=F"), {"chart": 1})
        args = run.call_args[0][0]
        self.assertEqual(args[0], "/usr/bin/curl")
        self.assertIn("BZ%3DF?range=1mo&interval=1d", args[-1])

    def test_calendar_year(self):
        from infotafel.sources.info import feed_urls
        self.assertEqual(feed_urls("https://x/?jahr={jahr}", 2026, 2027),
                         [(2026, "https://x/?jahr=2026"), (2027, "https://x/?jahr=2027")])
        self.assertEqual(feed_urls("https://x/a.ics", 2026, 2027), [(2026, "https://x/a.ics")])

    def test_tankerkoenig(self):
        cfg = demo_config()
        d = {"ok": True, "stations": [
            {"id": "a", "brand": "ARAL", "name": "x", "street": "ERLANGER STR.", "houseNumber": "1",
             "place": "HERZOGENAURACH", "dist": 1.2, "e5": 1.799, "e10": 1.739, "diesel": 1.659, "isOpen": True},
            {"id": "b", "brand": "JET", "name": "y", "street": "", "place": "", "dist": 2.0,
             "e5": 1.749, "e10": 1.689, "diesel": None, "isOpen": True},
            {"id": "c", "brand": "Zu", "name": "z", "street": "", "place": "", "dist": 0.5,
             "e5": 1.5, "diesel": 1.5, "isOpen": False},
        ]}
        st = parse_stations(d, cfg)
        self.assertEqual([s.id for s in st], ["b", "a"])
        self.assertIsNone(st[0].prices["diesel"])
        cfg["fuel"]["station_ids"] = ["a"]
        self.assertEqual([s.id for s in parse_stations(d, cfg)], ["a"])

    def test_route(self):
        d = {"routes": [{"summary": {"travelTimeInSeconds": 1680, "historicTrafficTravelTimeInSeconds": 1200,
                                     "noTrafficTravelTimeInSeconds": 1100,
                                     "arrivalTime": "2026-10-30T07:58:00+01:00"}}]}
        r = parse_route(d, "Büro", TZ)
        self.assertEqual((r.minutes, r.typical_minutes, r.extra_minutes), (28, 20, 8))

    def test_autobahn(self):
        d = {"warning": [
            {"title": "A73 | Erlangen-Nord - Baiersdorf-Süd", "subtitle": "Nürnberg Richtung Bamberg",
             "description": ["Beginn: 30.10.26 um 07:12", "A73 Nürnberg -> Bamberg", "Unfall, Stau"],
             "coordinate": {"lat": "49.62", "long": "11.01"}, "future": False},
            {"title": "A73 | weit weg", "coordinate": {"lat": "50.9", "long": "11.0"}, "future": False},
        ]}
        items = parse_autobahn(d, "A73", (49.5672, 10.8819), 25)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "unfall")
        self.assertIn("Unfall", items[0].text)

    def test_alerts(self):
        d = {"alerts": [{"status": "actual", "severity": "moderate", "event_de": "STURMBÖEN",
                         "headline_de": "Amtliche WARNUNG vor STURMBÖEN", "description_de": "Es treten …",
                         "onset": "2026-10-30T13:00:00+00:00", "expires": "2026-10-31T05:00:00+00:00"}]}
        w = parse_alerts(d, TZ)[0]
        self.assertEqual((w.event, w.onset.hour), ("STURMBÖEN", 14))

    def test_pollen(self):
        d = {"content": [{"region_id": 120, "partregion_id": 123, "Pollen": {
            "Graeser": {"today": "1-2", "tomorrow": "1"}, "Hasel": {"today": "0", "tomorrow": "-1"}}}]}
        p = parse_pollen(d, 123)
        self.assertEqual(p["Gräser"], (1.5, 1.0))
        self.assertEqual(p["Hasel"], (0.0, None))

    def test_feed(self):
        raw = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
        <item><title>Erste &amp; beste</title><pubDate>Fri, 30 Oct 2026 07:12:00 +0100</pubDate></item>
        <item><title>Zweite</title></item></channel></rss>"""
        items = parse_feed(raw, TZ)
        self.assertEqual(items[0].title, "Erste & beste")
        self.assertEqual(items[0].published.hour, 7)

    def test_chart(self):
        base = int(at(2026, 10, 26, 9).timestamp())
        d = {"chart": {"result": [{"meta": {"regularMarketPrice": 110.0, "regularMarketTime": base + 4 * 86400,
                                            "chartPreviousClose": 90},
                                   "timestamp": [base + i * 86400 for i in range(5)],
                                   "indicators": {"quote": [{"close": [100, 101, None, 105, 109]}]}}]}}
        q = parse_chart(d, {"symbol": "X", "name": "X"}, TZ)
        self.assertEqual(q.previous, 105)
        self.assertEqual(q.history, [100, 101, 105, 110.0])
        self.assertAlmostEqual(q.change_pct, 4.7619, places=3)

    def test_weather_models(self):
        from unittest import mock
        from infotafel.sources import weather
        daily = {"daily": {"time": ["2026-11-30"], "weather_code": [3], "temperature_2m_max": [5.0],
                           "temperature_2m_min": [1.0], "precipitation_sum": [0.0]}}

        def fake(url, params):
            if "daily" in params:
                return daily
            if params["models"] == weather.ICON_D2 and outside_d2:
                return {"current": {"temperature_2m": None, "weather_code": None}}
            return {"current": {"temperature_2m": 4.2, "weather_code": 61, "is_day": 1}}

        for outside_d2, expected in ((False, ["dwd_icon_d2_native", "icon_seamless"]),
                                     (True, ["dwd_icon_d2_native", "icon_seamless", "icon_seamless"])):
            with mock.patch.object(weather, "get_json", side_effect=fake) as g:
                w = weather.fetch_weather(demo_config())
            self.assertEqual([c[0][1]["models"] for c in g.call_args_list], expected)
            self.assertEqual((w.temperature, w.weather_code, len(w.days)), (4.2, 61, 1))

    def test_moon(self):
        self.assertEqual(moon(at(2026, 10, 26, 6)).name, "Vollmond")
        self.assertLess(moon(at(2026, 11, 9, 12)).illumination, 0.03)


class TweaksTest(unittest.TestCase):
    def test_day_code(self):
        from infotafel.icons import day_code
        self.assertEqual(day_code(61, 0.0), 3)      # Regen-Code, aber trocken -> Wolken
        self.assertEqual(day_code(51, None), 3)
        self.assertEqual(day_code(61, 2.5), 61)
        self.assertEqual(day_code(0, 0.0), 0)
        self.assertEqual(day_code(95, 0.0), 95)     # Gewitter bleibt

    def test_feed_config(self):
        cfg = demo_config()
        cfg["news"]["feeds"] = ["https://a/rss", {"title": "B", "url": "https://b/rss"}]
        cfg = config_mod.validate(cfg)
        self.assertEqual(cfg["news"]["feeds"], [{"url": "https://a/rss", "title": "", "exclude": []},
                                                {"url": "https://b/rss", "title": "B", "exclude": []}])

    def test_select_headlines(self):
        from infotafel.sources.info import Headline, select_headlines
        now = at(2026, 11, 9, 18, 0)
        items = [Headline("Region Bautzen", at(2026, 8, 15, 13, 26)),
                 Headline("Region Leipzig", at(2026, 9, 22, 9, 41)),
                 Headline("Wetter", at(2026, 11, 9, 6, 20)),
                 Headline("Ältere Meldung", at(2026, 11, 9, 8, 0)),
                 Headline("Neue Meldung", at(2026, 11, 9, 17, 0)),
                 Headline("Ohne Datum", None)]
        got = [h.title for h in select_headlines(items, ["^Wetter$"], 48, now)]
        self.assertEqual(got, ["Neue Meldung", "Ältere Meldung", "Ohne Datum"])
        got = [h.title for h in select_headlines(items, [], 0, now)]
        self.assertEqual(got[:2], ["Neue Meldung", "Ältere Meldung"])
        self.assertEqual(len(got), 6)

    def test_feed_rotation(self):
        from infotafel.render import Context
        from infotafel.sources.info import Feed, Headline
        from infotafel.views.nachrichten import pick_feed
        cfg = demo_config()
        feeds = [Feed(f"F{i}", "u", [Headline(f"h{i}", None)]) for i in range(3)]
        feeds.append(Feed("kaputt", "u", None))
        seen = []
        for k in range(3):   # drei Runden à 4 Ansichten x 5 min
            now = at(2026, 11, 9, 10, 0) + timedelta(minutes=20 * k)
            ctx = Context(cfg, None, now, "nachrichten", list(VIEWS), [])
            title, items, right = pick_feed(ctx, feeds)
            seen.append(title)
            self.assertTrue(right.endswith("/3"))
        self.assertEqual(sorted(seen), ["F0", "F1", "F2"])
        cfg["news"]["rotate"] = False
        ctx = Context(cfg, None, at(2026, 11, 9, 10, 0), "nachrichten", list(VIEWS), [])
        self.assertEqual(len(pick_feed(ctx, feeds)[1]), 3)

    def test_route_max_speed(self):
        from unittest import mock
        from infotafel.sources import mobility
        cfg = demo_config()
        cfg["traffic"]["routes"] = [{"name": "A", "from": [1, 2], "to": [3, 4]},
                                    {"name": "B", "from": [1, 2], "to": [3, 4], "max_speed_kmh": 0}]
        reply = {"routes": [{"summary": {"travelTimeInSeconds": 600}}]}
        with mock.patch.object(mobility, "get_json", return_value=reply) as g:
            mobility.fetch_routes(cfg)
        self.assertEqual(g.call_args_list[0][0][1]["vehicleMaxSpeed"], 130)
        self.assertNotIn("vehicleMaxSpeed", g.call_args_list[1][0][1])

    def test_minor_warning_tomorrow(self):
        # Herzogenaurach, So 15.11. nachmittags: Windböen-Warnung (Stufe 1) für Mo 06–18 Uhr
        from types import SimpleNamespace
        from infotafel.app import warnings_for
        from infotafel.sources.weather import Warning
        from infotafel.views.wetter import _no_warning_text
        now = at(2026, 11, 15, 16, 0)
        boeen = Warning("minor", "WINDBÖEN", "Amtliche WARNUNG vor WINDBÖEN", "Es treten Windböen …",
                        at(2026, 11, 16, 6), at(2026, 11, 16, 18))
        cfg = demo_config()
        values = demo_values(now)
        values["warnings"], values["floods"] = [boeen], []
        data = StaticData(cfg, values)

        self.assertEqual(warnings_for(cfg, data, now), [boeen])
        self.assertEqual(warnings_for(cfg, data, now, night=True), [])
        self.assertEqual(len(make_frame(cfg, data, now, "wetter").to_buffer()), 48000)

        def text(cfg, now):
            return _no_warning_text(SimpleNamespace(cfg=cfg, data=data, now=now))
        cfg["warnings"]["min_severity"] = "moderate"
        self.assertEqual(warnings_for(cfg, data, now), [])
        self.assertEqual(text(cfg, now), "Keine Warnung ab Stufe 2 · 1 schwächere ausgeblendet")
        cfg["warnings"]["min_severity"] = "minor"
        self.assertEqual(text(cfg, at(2026, 11, 15, 5, 0)), "Keine aktuelle Warnung · ab Mo 06:00: Windböen")

    def test_flood_and_wind(self):
        # Herzogenaurach, 23.12.2026: Hochwasser-Vorwarnung und Windböen (beide Stufe 1)
        from infotafel.app import warnings_for
        from infotafel.render import until
        from infotafel.sources.weather import Warning, parse_flood
        now = at(2026, 12, 23, 14, 0)
        flood = parse_flood({"status": "Actual", "msgType": "Alert", "info": [{
            "language": "de-DE", "severity": "Unknown", "headline": "Vorwarnung Hochwassergefahr",
            "description": "Pegel steigen<br/>an &amp; mehr", "onset": "2026-12-23T08:00:00+01:00",
            "expires": "2026-12-26T10:00:00+01:00"}]}, TZ)
        self.assertEqual((flood.severity, flood.event, flood.description),
                         ("minor", "HOCHWASSERGEFAHR", "Pegel steigen an & mehr"))
        self.assertEqual(until(flood.expires, now), "SA 10:00")
        self.assertIsNone(parse_flood({"msgType": "Cancel", "info": [{}]}, TZ))

        def wind(severity):
            return Warning(severity, "WINDBÖEN", "", "", at(2026, 12, 23, 6), at(2026, 12, 24, 18))
        cfg = demo_config()
        for severity, first in (("minor", flood), ("moderate", None)):
            w = wind(severity)
            data = StaticData(cfg, {**demo_values(now), "warnings": [w], "floods": [flood]})
            self.assertEqual(warnings_for(cfg, data, now)[0], first or w)
        # Fällt eine Quelle aus, bleibt die andere sichtbar
        data = StaticData(cfg, {"floods": [flood]})
        self.assertEqual(warnings_for(cfg, data, now), [flood])

    def test_fetch_floods_by_location(self):
        import urllib.error
        from unittest import mock
        from infotafel.sources import weather
        cfg = demo_config()

        def box(x0, x1):
            return {"features": [{"geometry": {"type": "Polygon", "coordinates": [
                [[x0, 49], [x1, 49], [x1, 50], [x0, 50], [x0, 49]]]}}]}

        def fake(url, *a, **kw):
            if url.endswith("mapData.json"):
                return [{"id": i, "type": "Alert"} for i in ("hier", "dort", "weg")]
            if "weg" in url:
                raise urllib.error.HTTPError(url, 404, "", {}, None)
            if url.endswith(".geojson"):
                return box(10, 11) if "hier" in url else box(12, 13)
            self.assertIn("hier", url)
            return {"info": [{"language": "DE", "severity": "Severe", "headline": "Hochwasserwarnung"}]}
        with mock.patch.object(weather, "get_json", fake), mock.patch.dict(weather._areas, clear=True):
            floods = weather.fetch_floods(cfg)
        self.assertEqual([(w.severity, w.event) for w in floods], [("severe", "HOCHWASSER")])

    def test_many_routes_render(self):
        from infotafel.sources.mobility import RouteTime
        now = at(2026, 11, 9, 7, 30)
        cfg = demo_config()
        values = demo_values(now)
        values["routes"] += [RouteTime("Oma", 34, 29, None), RouteTime("Ferienhaus", 152, 150, None)]
        f = make_frame(cfg, StaticData(cfg, values), now, "unterwegs")
        self.assertEqual(len(f.to_buffer()), 48000)


class RenderTest(unittest.TestCase):
    def test_all_views_demo(self):
        now = at(2026, 10, 30, 7, 30)
        cfg = demo_config()
        data = StaticData(cfg, demo_values(now))
        for v in VIEWS:
            f = make_frame(cfg, data, now, v)
            self.assertEqual(f.image.size, (800, 480))
            self.assertEqual(len(f.to_buffer()), 48000)

    def test_all_views_without_data(self):
        """Nichts eingerichtet, nichts geladen: darf nicht abstürzen."""
        now = at(2026, 12, 24, 23, 30)
        cfg = config_mod.load()
        data = StaticData(cfg, {})
        for name, c in data.sources.items():
            c.configured = name in ("weather", "news")
        for v in VIEWS:
            f = make_frame(cfg, data, now, v)
            self.assertEqual(len(f.to_buffer()), 48000)

    def test_render_does_not_fall_back_to_error_page(self):
        import logging
        now = at(2026, 10, 30, 12, 0)
        cfg = demo_config()
        data = StaticData(cfg, demo_values(now))
        with self.assertNoLogs("infotafel.views", level=logging.ERROR):
            for v in VIEWS:
                make_frame(cfg, data, now, v)


class ServerTest(unittest.TestCase):
    def test_etag_304(self):
        now = datetime.now(TZ)
        cfg = demo_config()
        srv = Server(cfg, StaticData(cfg, demo_values(now)))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(srv))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/image.bin") as r:
                body, tag = r.read(), r.headers["ETag"]
                self.assertEqual(len(body), 48000)
                self.assertGreaterEqual(int(r.headers["X-Sleep-Seconds"]), 60)
            req = urllib.request.Request(base + "/image.bin", headers={"If-None-Match": tag})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 304)
            with urllib.request.urlopen(base + "/image.png?view=wetter") as r:
                self.assertEqual(r.headers["Content-Type"], "image/png")
            with urllib.request.urlopen(base + "/status.json") as r:
                self.assertIn("weather", json.loads(r.read()))
            with urllib.request.urlopen(base + "/") as r:
                self.assertIn(b"Infotafel", r.read())
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
