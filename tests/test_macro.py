from datetime import UTC, datetime, timedelta
import unittest
from unittest.mock import Mock

import requests

from filters import classify
from macro import macro_candidates
from models import Candidate


FOMC = "https://www.federalreserve.gov/newsevents/pressreleases/monetary"
BLS = "https://www.bls.gov/news.release/archives/cpi_"
BEA = "https://www.bea.gov/news/2026/personal-income-and-outlays-"


def release(title, url, stamp, entity, summary=""):
    return Candidate(title, url, "Official release", "news", stamp, summary, entity, verified=True)


class MacroTests(unittest.TestCase):
    def enrich(self, records, clock, load):
        return macro_candidates(records, clock, max_age_minutes=24 * 60, load_text=load)

    def test_fed_reports_hold_and_hike_levels_with_basis_points(self):
        october = datetime(2026, 10, 28, 18, tzinfo=UTC)
        september = datetime(2026, 9, 16, 18, tzinfo=UTC)
        hold = release("Federal Reserve issues FOMC statement", FOMC + "20261028a.htm", october, "Fed Rate")
        hike = release("Federal Reserve issues FOMC statement", FOMC + "20260916a.htm", september, "Fed Rate")
        minutes = release("Minutes of the Federal Open Market Committee", FOMC + "20261028b.htm",
                          october + timedelta(minutes=5), "Fed Rate")
        pages = {
            hold.url: "The Committee decided to maintain the target range for the federal funds rate at 3.75 to 4.0 percent.",
            hike.url: "The Committee decided to raise the target range for the federal funds rate by 1/4 percentage point to 3-3/4 to 4 percent.",
        }
        load = Mock(side_effect=pages.__getitem__)
        current, = self.enrich([hike, hold, minutes], october + timedelta(minutes=20), load)
        self.assertEqual(current.title, "Fed holds at 3.75%–4.00% (0 bp change)")
        self.assertEqual(current.external_id, "fomc:2026-10-28")
        self.assertEqual(current.url, hold.url)
        load.assert_called_once_with(hold.url)
        change, = self.enrich([hike], september + timedelta(minutes=20), load)
        self.assertEqual(change.title, "Fed raises 25 bp to 3.75%–4.00%")
        self.assertEqual(classify(change).urgency, "CRITICAL")

    def test_fed_uses_previous_range_when_direction_has_no_explicit_delta(self):
        now = datetime(2026, 12, 9, 19, tzinfo=UTC)
        current = release("FOMC statement", FOMC + "20261209a.htm", now, "Fed Rate")
        prior = release("FOMC statement", FOMC + "20261028a.htm", now - timedelta(days=42), "Fed Rate")
        text = {
            current.url: "The Committee voted to lower the target range for the federal funds rate to 3.50–3.75 percent.",
            prior.url: "The Committee decided to maintain the target range for the federal funds rate at 3.75 to 4 percent.",
        }
        load = Mock(side_effect=text.__getitem__)
        enriched, = self.enrich([current, prior], now, load)
        self.assertEqual(enriched.title, "Fed cuts 25 bp to 3.50%–3.75%")
        self.assertEqual(load.call_count, 2)

    def test_cpi_keeps_monthly_change_when_annual_comparison_is_unavailable(self):
        published = datetime(2026, 11, 10, 13, tzinfo=UTC)
        current = release("CPI rose in October", BLS + "11102026.htm", published, "US Inflation")
        prior = release("CPI rose in September", BLS + "10142026.htm", published - timedelta(days=27), "US Inflation",
                        "The Consumer Price Index for All Urban Consumers (CPI-U) rose 0.6 percent in September.")
        load = Mock(return_value=(
            "CONSUMER PRICE INDEX - OCTOBER 2026 "
            "The Consumer Price Index for All Urban Consumers (CPI-U) increased 0.4 percent in October. "
            "The index for all items less food and energy rose 0.3 percent in October. "
            "BLS cannot publish 12-month percent changes for October 2026. Table A."
        ))
        enriched, = self.enrich([prior, current], published + timedelta(hours=8), load)
        self.assertEqual(enriched.title, "Oct CPI +0.4% MoM (was +0.6%), core +0.3% MoM, YoY unavailable")
        self.assertEqual(enriched.external_id, "cpi:2026-10")
        load.assert_called_once_with(current.url)

    def test_pce_keeps_current_and_prior_headline_and_core_values(self):
        published = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
        current = release("Personal Income and Outlays, October 2026", BEA + "october-2026", published, "US Inflation")
        prior = release("Personal Income and Outlays, September 2026", BEA + "september-2026",
                        published - timedelta(days=27), "US Inflation")
        pages = {
            current.url: "From the preceding month, the PCE price index for October increased 0.3 percent. "
                         "Excluding food and energy, the PCE price index increased 0.2 percent. "
                         "From the same month one year ago, the PCE price index for October increased 3.8 percent. "
                         "Excluding food and energy, the PCE price index increased 3.3 percent from one year ago.",
            prior.url: "From the same month one year ago, the PCE price index for September increased 3.6 percent. "
                       "Excluding food and energy, the PCE price index increased 3.1 percent.",
        }
        enriched, = self.enrich([current, prior], published, Mock(side_effect=pages.__getitem__))
        self.assertEqual(enriched.title, "Oct PCE 3.8% YoY (was 3.6%), core 3.3% YoY (was 3.1%), +0.3% MoM")
        self.assertEqual(classify(enriched).category, "US INFLATION")
        incomplete, = self.enrich([current, prior], published, Mock(side_effect=[
            pages[current.url], requests.Timeout(),
        ]))
        self.assertEqual(incomplete.title, "Oct PCE 3.8% YoY, core 3.3% YoY, +0.3% MoM")

    def test_stale_and_unverified_releases_do_not_fetch_articles(self):
        now = datetime(2026, 11, 25, 20, tzinfo=UTC)
        old = release("FOMC statement", FOMC + "20261028a.htm", now - timedelta(days=2), "Fed Rate")
        wrong_host = release("FOMC statement", "https://example.org/monetary20261125a.htm", now, "Fed Rate")
        load = Mock()
        self.assertEqual(self.enrich([old, wrong_host], now, load), [])
        load.assert_not_called()

    def test_cpi_yoy_not_misread_as_mom_and_zero_denominator_rate_is_ignored(self):
        from macro import _cpi_print, _fed_decision
        cpi = _cpi_print(
            "The index for all items less food and energy rose 3.1 percent over the last 12 months."
        )
        self.assertIsNone(cpi.core_mom)
        self.assertEqual(str(cpi.core_yoy), "3.1")
        self.assertIsNone(_fed_decision(
            "The Committee decided to maintain the target range for the federal funds rate at 3-1/0 to 4 percent."
        ))
