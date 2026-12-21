from __future__ import annotations

import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("open_meteo_ingest", ROOT / "scripts" / "fetch_open_meteo_daily.py")
assert SPEC and SPEC.loader
INGEST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INGEST)


CITY = {
    "code": "beijing",
    "city": "北京",
    "province": "北京市",
    "latitude": 39.9042,
    "longitude": 116.4074,
}
WEATHER = {
    "latitude": 39.9,
    "longitude": 116.4,
    "current": {
        "time": "2026-07-11T12:00",
        "temperature_2m": 31.2,
        "relative_humidity_2m": 48,
        "precipitation": 0.0,
        "weather_code": 1,
        "wind_speed_10m": 8.1,
        "wind_direction_10m": 180,
        "surface_pressure": 999.4,
    },
}
AIR = {
    "latitude": 40.0,
    "longitude": 116.5,
    "current": {
        "time": "2026-07-11T12:00",
        "european_aqi": 72,
        "us_aqi": 88,
        "pm10": 38.2,
        "pm2_5": 26.4,
        "carbon_monoxide": 210.0,
        "nitrogen_dioxide": 17.1,
        "sulphur_dioxide": 4.2,
        "ozone": 91.0,
    },
}


class OpenMeteoIngestTests(unittest.TestCase):
    def test_default_cities_cover_the_full_platform(self) -> None:
        cities = INGEST.load_cities(INGEST.DEFAULT_CONFIG)
        self.assertEqual(len(cities), 60)
        self.assertEqual(len({city["city"] for city in cities}), 60)
        self.assertTrue({"beijing", "shanghai", "guangzhou", "shenzhen", "chengdu", "hangzhou"}
                        <= {city["code"] for city in cities})

    def test_batch_validates_both_location_lists_before_pairing(self) -> None:
        cities = INGEST.load_cities(INGEST.DEFAULT_CONFIG)[:2]
        second = {**cities[1], "location_id": 1}
        weather = [WEATHER, {**WEATHER, **second}]
        air = [AIR, {**AIR, **second}]
        with patch.object(INGEST, "fetch_json", side_effect=[weather, air]) as fetch:
            self.assertEqual(INGEST.fetch_batch(cities, 1, 0), list(zip(weather, air)))
            self.assertEqual(fetch.call_count, 2)
        for invalid in (air[:1], air[::-1], [AIR, {**AIR, "location_id": 1}]):
            with patch.object(INGEST, "fetch_json", side_effect=[weather, invalid]):
                with self.assertRaises(INGEST.IngestionError):
                    INGEST.fetch_batch(cities, 1, 0)
        with patch.object(INGEST, "fetch_json", side_effect=[WEATHER, AIR]):
            self.assertEqual(INGEST.fetch_batch([CITY], 1, 0), [(WEATHER, AIR)])

    def test_failure_in_one_batch_does_not_drop_later_cities(self) -> None:
        cities = INGEST.load_cities(INGEST.DEFAULT_CONFIG)[:11]
        with patch.object(INGEST, "fetch_batch", side_effect=[INGEST.IngestionError("timeout"), [(WEATHER, AIR)]]):
            pairs = list(INGEST.city_responses(cities, INGEST.parse_args([])))
        self.assertEqual(len(pairs), 11)
        self.assertTrue(all(isinstance(response, INGEST.IngestionError) for _, response in pairs[:10]))
        self.assertEqual(pairs[-1], (cities[-1], (WEATHER, AIR)))

    @patch("builtins.print")
    def test_partial_failure_keeps_last_success_and_survives_full_outage(self, _print) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = INGEST.parse_args([
                "--fixture-dir", directory, "--cities", "beijing,shanghai",
                "--output-csv", str(root / "history.csv"), "--latest-json", str(root / "latest.json"),
                "--report-json", str(root / "report.json"), "--raw-dir", str(root / "raw"),
            ])

            def write_fixture(code, kind, data):
                (root / f"{code}_{kind}.json").write_text(json.dumps(data), encoding="utf-8")

            def records():
                snapshot = json.loads(args.latest_json.read_text(encoding="utf-8"))
                return {r["city_code"]: r for r in snapshot["records"]}

            for code in ("beijing", "shanghai"):
                write_fixture(code, "weather", WEATHER)
                write_fixture(code, "air_quality", AIR)
            self.assertEqual(INGEST.run(args), 0)
            before = records()
            write_fixture("shanghai", "air_quality", {"current": {**AIR["current"], "pm10": -1}})
            write_fixture("beijing", "weather", {"current": {**WEATHER["current"], "time": "2026-07-11T13:00"}})
            args.allow_partial = True
            self.assertEqual(INGEST.run(args), 0)
            self.assertEqual(records()["shanghai"], before["shanghai"])
            self.assertNotEqual(records()["beijing"]["weather_observed_at"], before["beijing"]["weather_observed_at"])
            self.assertEqual(INGEST.count_csv_rows(args.output_csv), 3)
            report = json.loads(args.report_json.read_text(encoding="utf-8"))
            self.assertEqual(report["failure_count"], 1)
            self.assertEqual(json.loads(args.latest_json.read_text(encoding="utf-8"))["failed_cities"], ["上海"])
            self.assertEqual(report["last_success_by_city"]["shanghai"], before["shanghai"]["fetched_at_utc"])
            args.cities = "beijing"
            self.assertEqual(INGEST.run(args), 0)
            self.assertEqual(records()["shanghai"], before["shanghai"])
            self.assertEqual(INGEST.count_csv_rows(args.output_csv), 3)
            before_failure = args.latest_json.read_bytes()
            write_fixture("beijing", "weather", {})
            self.assertEqual(INGEST.run(args), 1)
            self.assertEqual(args.latest_json.read_bytes(), before_failure)

    def test_normalizes_weather_and_air_quality(self) -> None:
        row = INGEST.normalized_record(
            CITY,
            WEATHER,
            AIR,
            "2026-07-11T04:01:00+00:00",
            "weather.json",
            "air.json",
        )
        self.assertEqual(row["city"], "北京")
        self.assertEqual(row["data_kind"], "forecast_model_current")
        self.assertEqual(row["temperature_c"], 31.2)
        self.assertEqual(row["pm25_ug_m3"], 26.4)
        self.assertEqual(len(row["raw_sha256"]), 64)

    def test_rejects_missing_required_pollutant(self) -> None:
        bad_air = {**AIR, "current": {**AIR["current"], "pm2_5": None}}
        with self.assertRaises(INGEST.IngestionError):
            INGEST.normalized_record(CITY, WEATHER, bad_air, "now", "weather.json", "air.json")

    def test_csv_upsert_is_idempotent(self) -> None:
        row = INGEST.normalized_record(CITY, WEATHER, AIR, "first", "weather.json", "air.json")
        updated = {**row, "fetched_at_utc": "second"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.csv"
            self.assertEqual(INGEST.upsert_csv(path, [row]), 1)
            self.assertEqual(INGEST.upsert_csv(path, [updated]), 1)
            with path.open("r", encoding="utf-8-sig", newline="") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(rows[0]["fetched_at_utc"], "second")
            self.assertEqual(INGEST.count_csv_rows(path), 1)

    def test_count_csv_rows_returns_zero_for_missing_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(INGEST.count_csv_rows(Path(directory) / "missing.csv"), 0)

    def test_city_urls_use_shanghai_timezone_and_cams_global(self) -> None:
        weather_url, air_url = INGEST.build_urls(CITY)
        self.assertIn("timezone=Asia%2FShanghai", weather_url)
        self.assertIn("domains=cams_global", air_url)


if __name__ == "__main__":
    unittest.main()
