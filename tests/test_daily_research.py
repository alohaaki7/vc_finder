import unittest
from datetime import datetime
from unittest.mock import patch

import daily_research


class FakeTreg(daily_research.Treg):
    def __init__(self, google=None, overview=None):
        super().__init__("token", 1.0)
        self._google = google or []
        self._overview = overview or {}

    def google(self, query):
        return self._google

    def ai_overview(self, prompt):
        return self._overview

    def ranked_keywords(self, domain):
        return []


def lead(name, sold="$5M", code="likely_new", filed="2026-10-20", **extra):
    return {"name": name, "amount_sold": sold, "manager_status_code": code, "filing_date": filed,
            "sec_number": name, "sec_people": "Ada Lovelace", **extra}


class QueueTests(unittest.TestCase):
    def test_raised_first_then_new_then_fund2_and_skip_done(self):
        leads = [
            lead("Small Fund I, LP", sold="$0"),
            lead("Raised Fund I, LP", sold="$8M"),
            lead("Big Raise Fund I, LP", sold="$15M"),
            lead("Second Fund II, LP", code="existing_manager", fund2_raise=True),
            lead("AI Continuation Vehicle I, LLC", sold="$4M"),
            lead("Done Fund I, LP", sold="$9M"),
        ]
        queue = daily_research.build_queue(leads, {"Done Fund I, LP"}, datetime(2026, 10, 29))
        self.assertEqual([item[1]["name"] for item in queue], [
            "Big Raise Fund I, LP", "Raised Fund I, LP", "Small Fund I, LP", "Second Fund II, LP",
        ])

    def test_deal_vehicles_and_non_venture_funds_are_skipped(self):
        skipped = [
            "PURDUE ALUMNI FUND I - ROLL TACK LLC", "Mentors Fund II, LP - F2", "MW VC Prometheus-II, LLC",
            "Beillion Capital LLC Project Forma", "FH Venture Partners 2026, LLC", "LF Capital Fund GP, L.P.",
            "Benchmark Partners Founders' Fund 2, L.P.", "Everstone Capital Partners Trust",
            "Kedaara Capital Public Markets Fund I", "Flatiron PO Financing Fund I LLC",
            "RM Gov Pointe Investors LLC",
        ]
        kept = ["FinanceWise Ventures - Fast Forward Fund I, L.P.", "Black Opal Ventures Fund II - Primary Fund, L.P.",
                "Sway Growth Opportunity Fund I, L.P."]
        queue = daily_research.build_queue([lead(name) for name in skipped + kept], set(), datetime(2026, 10, 29))
        self.assertEqual(sorted(item[1]["name"] for item in queue), sorted(kept))

    def test_one_lead_per_manager(self):
        leads = [
            lead("Voltage Ventures Opportunity I LP", sold="$9M"),
            lead("Maple Syrup Ventures, Fund MIV, LLC", sold="$4M"),
            lead("Maple Syrup Ventures, Fund MV, LLC", sold="$0"),
            lead("Valhalla Ventures Fund I LP", sold="$2M"),
        ]
        queue = daily_research.build_queue(
            leads, set(), datetime(2026, 10, 29), {daily_research.manager_key("Voltage Ventures Fund I LP")})
        self.assertEqual([item[1]["name"] for item in queue],
                         ["Maple Syrup Ventures, Fund MIV, LLC", "Valhalla Ventures Fund I LP"])

    def test_adviser_and_inbox_leads_join_the_queue_in_order(self):
        def adviser(name, registered, site=""):
            return {"name": daily_research.tidy_name(name), "brand": daily_research.adviser_brand(name),
                    "source": "SEC adviser registration",
                    "sec_number": "adv-" + name, "filing_date": registered, "record_site": site,
                    "record_name": "SEC adviser record", "record_complete": True, "sec_people": ""}
        leads = [
            lead("Raised Fund I, LP", sold="$8M"),
            lead("Quiet Fund I, LP", sold="$0"),
            lead("Old Hand Capital Fund IV, LP", code="existing_manager"),
        ]
        advisers = [
            adviser("NEW SITE VENTURES MANAGEMENT, LLC", "2026-10-01", "https://newsite.vc"),
            adviser("NEW NOSITE VENTURES, LLC", "2026-09-01"),
            adviser("YOUNG SOCIAL CAPITAL", "2024-05-01", "https://www.linkedin.com/company/young-social"),
            adviser("YOUNG WITHSITE CAPITAL", "2024-05-01", "https://youngwithsite.com"),
            adviser("OLD HAND CAPITAL MANAGEMENT LLC", "2026-10-10"),
            adviser("RAISED MANAGEMENT LLC", "2026-10-10"),
        ]
        inbox = daily_research.inbox_leads([{"fund": "Seen On X Ventures", "people": "Ada Lovelace, Alan Turing",
                                             "website": "", "link": "https://x.com/i/status/1", "source": "Found on X",
                                             "added_on": "2026-10-28"}])
        queue = daily_research.build_queue(leads, set(), datetime(2026, 10, 29), set(), advisers, inbox)
        self.assertEqual([(priority, item["name"]) for priority, item in queue], [
            ("Found on X", "Seen On X Ventures"),
            ("Raised $1-20M", "Raised Fund I, LP"),
            ("New VC adviser", "New Nosite Ventures, LLC"),
            ("New VC adviser", "New Site Ventures Management, LLC"),
            ("New first fund", "Quiet Fund I, LP"),
            ("Young firm, no site on record", "Young Social Capital"),
        ])
        self.assertEqual(queue[0][1]["sec_people"], "Ada Lovelace; Alan Turing")

    def test_grok_find_by_an_established_manager_is_left_out_but_a_hand_added_one_stays(self):
        leads = [lead("Old Hand Capital Fund IV, LP", code="existing_manager")]
        rows = [{"fund": "Old Hand Capital Fund V", "source": "Grok", "added_on": "2026-10-28"},
                {"fund": "Old Hand Capital Growth", "source": "Added by you", "added_on": "2026-10-28"},
                {"fund": "Brand New Ventures", "source": "Grok", "added_on": "2026-10-28"}]
        queue = daily_research.build_queue(leads, set(), datetime(2026, 10, 29), set(), [],
                                           daily_research.inbox_leads(rows))
        self.assertEqual([(priority, item["name"]) for priority, item in queue],
                         [("Added by you", "Old Hand Capital Growth"), ("Grok", "Brand New Ventures")])

    def test_fund_momentum_lead_uses_its_profile_site_and_keeps_the_note(self):
        rows = [{"fund": "Ascension Capital", "source": "Fund Momentum", "added_on": "2026-11-27",
                 "website": "https://ascensioncapital.vc/", "linkedin": "https://www.linkedin.com/company/ascensioncapitalvc",
                 "link": "https://fundmomentum.vc/blog/ascension", "people": "",
                 "note": "Flagged by Fund Momentum: first close of C$30M, pre-seed, reported 2026-11-27."}]
        lead_row = daily_research.inbox_leads(rows)[0]

        class DeadTreg(FakeTreg):
            def google(self, query):
                return None
        with patch.object(daily_research.grade_websites, "grade_site",
                          return_value={"grade": "adequate", "words": 800, "linkedin": ""}):
            row = daily_research.research("Fund Momentum", lead_row, DeadTreg())
        self.assertEqual((row["website"], row["site_status"], row["source"]),
                         ("https://ascensioncapital.vc/", "Has a site", "Fund Momentum"))
        self.assertEqual(row["linkedin"], "https://www.linkedin.com/company/ascensioncapitalvc")
        self.assertTrue(row["note"].startswith("Flagged by Fund Momentum"))

    def test_adviser_names_become_firm_names(self):
        cases = {
            "FIRST RAYS VENTURE PARTNERS MANAGEMENT COMPANY": "First Rays Venture Partners",
            "ROGUE WOMEN'S FUND MANAGEMENT, LLC": "Rogue Women's Fund",
            "FIELD VENTURES M, LP": "Field Ventures",
            "ABG & CO INVESTMENT MANAGEMENT LLC": "Abg",
            "Dune Ventures Management, LP": "Dune Ventures",
            "SF1VC LLC": "SF1VC",
        }
        for name, brand in cases.items():
            self.assertEqual(daily_research.adviser_brand(name), brand)

    def test_brand_drops_legal_suffix_and_fund_number(self):
        self.assertEqual(daily_research.brand_of("Syntropy Ventures Fund I, LP"), "Syntropy Ventures")
        self.assertEqual(daily_research.brand_of("NeXeption Capital Fund I, L.P."), "NeXeption Capital")


class ResearchTests(unittest.TestCase):
    def test_no_site_and_database_results_become_pitch_points(self):
        treg = FakeTreg(
            google=[{"url": "https://pitchbook.com/x"}, {"url": "https://crunchbase.com/y"}],
            overview={"answer": "Atomus VC is a venture firm.", "citations": [{"url": "https://pitchbook.com/x"}]},
        )
        row = daily_research.research("Raised $1-20M", lead("Atomus Fund I, L.P."), treg, ai_check=True)
        self.assertEqual(row["offer"], "Website")
        self.assertEqual(row["site_status"], "No site")
        self.assertIn("No website found", row["pitch_points"])
        self.assertIn("pitchbook.com", row["pitch_points"])

    def test_site_cited_by_ai_is_used_when_google_misses_it(self):
        treg = FakeTreg(google=[], overview={
            "answer": "Cork & Vines is a hospitality fund.", "citations": [{"url": "https://corknvines.com/about"}]})
        with patch.object(daily_research.grade_websites, "grade_site", return_value={"grade": "adequate"}), \
                patch.object(daily_research, "site_confirms", return_value=True):
            row = daily_research.research("Raised $1-20M", lead("Cork & Vines Fund I, LP"), treg, ai_check=True)
        self.assertEqual(row["website"], "https://corknvines.com/")
        self.assertEqual(row["website_source"], "Google AI Overview source")
        self.assertEqual(row["site_status"], "Has a site")

    def test_ai_overview_is_off_unless_asked_for(self):
        treg = FakeTreg(google=[], overview={"answer": "Atomus is a fund.", "citations": []})
        row = daily_research.research("Raised $1-20M", lead("Atomus Fund I, L.P."), treg)
        self.assertEqual(row["ai_overview_knows_fund"], "")
        self.assertNotIn("AI", row["pitch_points"])

    def test_sites_are_sorted_by_facts_not_by_wording(self):
        cases = [
            ("", {}, "No site"),
            ("https://linkedin.com/company/x", {"grade": "social_only"}, "No site"),
            ("https://x.vc", {"grade": "broken"}, "Broken or empty"),
            ("https://x.vc", {"grade": "placeholder"}, "Broken or empty"),
            ("https://x.vc", {"grade": "thin_or_incomplete", "words": 6}, "Broken or empty"),
            # Missing sections found by keyword are not a verdict: a person has to look
            ("https://x.vc", {"grade": "thin_or_incomplete", "words": 1280}, "Has a site"),
            ("https://x.vc", {"grade": "adequate", "words": 900}, "Has a site"),
            ("https://x.vc", {"grade": "blocked", "words": ""}, "Has a site"),
        ]
        for website, grade, expected in cases:
            self.assertEqual(daily_research.site_status(website, grade), expected, grade)

    def test_nearly_empty_site_is_a_website_pitch_with_the_word_count(self):
        treg = FakeTreg(google=[{"url": "https://nexeption.com/"}])
        grade = {"grade": "thin_or_incomplete", "words": 6, "pages_checked": 1, "missing": "team; focus"}
        with patch.object(daily_research.grade_websites, "grade_site", return_value=grade), \
                patch.object(daily_research, "site_confirms", return_value=True):
            row = daily_research.research("Raised $1-20M", lead("NeXeption Capital Fund I, L.P."), treg)
        self.assertEqual((row["site_status"], row["offer"]), ("Broken or empty", "Website"))
        self.assertIn("nearly empty: 6 words on 1 page(s)", row["pitch_points"])
        self.assertNotIn("Missing", row["pitch_points"])


    def test_free_check_finds_the_site_at_a_usual_address_when_search_is_down(self):
        class DeadTreg(FakeTreg):
            def google(self, query):
                return None
        grade = {"grade": "placeholder", "evidence": "coming soon page", "words": 12}
        tried = []

        def confirms(url, brand, people, timeout=20):
            tried.append(url)
            return url == "https://atomus.vc/"
        with patch.object(daily_research, "site_confirms", side_effect=confirms), \
                patch.object(daily_research.grade_websites, "grade_site", return_value=grade):
            row = daily_research.research("Raised $1-20M", lead("Atomus Fund I, L.P."), DeadTreg())
        self.assertEqual((row["website"], row["searched"]), ("https://atomus.vc/", "no"))
        self.assertEqual(row["website_source"], daily_research.GUESSED_SITE_SOURCE)
        self.assertEqual((row["site_status"], row["offer"]), ("Broken or empty", "Website"))
        self.assertEqual(tried, ["https://atomus.com/", "https://atomus.vc/"])

    def test_no_site_at_usual_addresses_is_not_googled_yet_not_no_site(self):
        class DeadTreg(FakeTreg):
            def google(self, query):
                return None
        with patch.object(daily_research, "site_confirms", return_value=False):
            row = daily_research.research("New first fund", lead("Mido Capital Fund I, LP"), DeadTreg())
        self.assertEqual((row["site_status"], row["offer"], row["searched"]), ("Not Googled yet", "Check by hand", "no"))
        self.assertIn("Not checked on Google yet", row["pitch_points"])

    def test_retry_without_search_records_nothing(self):
        class DeadTreg(FakeTreg):
            def google(self, query):
                return None
        self.assertIsNone(daily_research.research("Raised $1-20M", lead("Atomus Fund I, L.P."), DeadTreg(),
                                                  free_check=False))

    def test_usual_addresses_for_a_brand(self):
        self.assertEqual(daily_research.guess_sites("Mido Capital")[:4], [
            "https://mido.capital/", "https://midocapital.com/", "https://midocapital.vc/", "https://mido.com/"])
        self.assertEqual(daily_research.guess_sites("Atomus")[:2], ["https://atomus.com/", "https://atomus.vc/"])
        self.assertLessEqual(len(daily_research.guess_sites("Valyria Capital Partners")), daily_research.MAX_GUESSES)
        self.assertEqual(daily_research.guess_sites("VC"), [])

    def adviser_lead(self, site=""):
        return {"name": "Field Ventures M, LP", "brand": "Field Ventures", "source": "SEC adviser registration",
                "sec_number": "adv-1", "filing_date": "2026-11-10", "phone": "(707) 548-5509", "sec_people": "",
                "record_site": site, "record_name": "SEC adviser record", "record_complete": True,
                "no_site_fact": "Lists no website on its SEC adviser registration (last filed 2026-11-10)"}

    def test_adviser_without_a_site_is_recorded_from_the_record_when_search_is_down(self):
        class DeadTreg(FakeTreg):
            def google(self, query):
                return None
        row = daily_research.research("New VC adviser", self.adviser_lead(), DeadTreg())
        self.assertEqual((row["site_status"], row["searched"], row["phone"]), ("No site", "no", "(707) 548-5509"))
        self.assertEqual(row["pitch_points"],
                         "Lists no website on its SEC adviser registration (last filed 2026-11-10). Not checked on Google.")

    def test_adviser_social_profile_counts_as_no_site_and_keeps_the_link(self):
        lead_row = self.adviser_lead("https://www.linkedin.com/company/field-ventures")
        row = daily_research.research("New VC adviser", lead_row, FakeTreg(google=[]))
        self.assertEqual((row["site_status"], row["searched"]), ("No site", "yes"))
        self.assertEqual(row["linkedin"], "https://www.linkedin.com/company/field-ventures")
        self.assertIn("The only site on its SEC adviser record is a linkedin.com profile.", row["pitch_points"])

    def test_reported_site_beats_a_search_guess_and_carries_contacts(self):
        treg = FakeTreg(google=[{"url": "https://fieldnotes.com/"}, {"url": "https://field.vc/team"}])
        grade = {"grade": "adequate", "words": 900, "emails": "hi@field.vc", "linkedin": "https://www.linkedin.com/company/field",
                 "flags": "established_signal: since 2010"}
        with patch.object(daily_research.grade_websites, "grade_site", return_value=grade):
            row = daily_research.research("New VC adviser", self.adviser_lead("field.vc"), treg)
        self.assertEqual((row["website"], row["website_source"]), ("https://field.vc/", "SEC adviser record"))
        self.assertEqual((row["google_own_site_rank"], row["emails"]), (2, "hi@field.vc"))
        self.assertIn('The site says "since 2010": probably not a new firm.', row["pitch_points"])

    def test_linkedin_links_reach_the_firm_not_its_portfolio(self):
        links = ("https://www.linkedin.com/company/alignai; https://www.linkedin.com/in/ada-lovelace; "
                 "https://www.linkedin.com/company/rogue-women-vc")
        self.assertEqual(daily_research.firm_linkedin(links, ["rogue", "women"]),
                         "https://www.linkedin.com/company/rogue-women-vc; https://www.linkedin.com/in/ada-lovelace")
        # Several company pages and none carries the brand: they are portfolio companies
        portfolio = "https://www.linkedin.com/company/alignai; https://www.linkedin.com/company/allvoicesco"
        self.assertEqual(daily_research.firm_linkedin(portfolio, ["rogue", "women"]), "")
        # A single company page is the firm's own even under another name
        self.assertEqual(daily_research.firm_linkedin("https://www.linkedin.com/company/80243337", ["across"]),
                         "https://www.linkedin.com/company/80243337")

    def test_rejected_token_stops_further_calls(self):
        class Response:
            status_code, headers = 401, {}
        treg = daily_research.Treg("token", 1.0)
        with patch.object(daily_research.requests, "request", return_value=Response()) as request:
            treg.google("first")
            treg.google("second")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(treg.why_unavailable, "treg rejected the token")

    def test_rejected_call_is_not_an_empty_result(self):
        class Response:
            status_code, headers = 401, {}
        treg = daily_research.Treg("token", 1.0)
        with patch.object(daily_research.requests, "request", return_value=Response()):
            self.assertIsNone(treg.google("anything"))

    def test_site_must_name_the_fund_or_a_partner(self):
        class Page:
            def __init__(self, text): self.text = text
        cases = [
            ("<title>FIDEXUS CAPITAL</title> We back founders.", "Fidexus Capital Equity Growth", [], True),
            ("<title>Syntropy Capital Advisors</title> Trusted advice.", "Syntropy Ventures", ["Adam Nanjee"], False),
            ("Olympus medical endoscopes", "776 Olympus", ["Alexis Ohanian"], False),
            ("Our team: Matthew Giampetroni", "Traverse Ventures", ["John Giampetroni"], True),
        ]
        for html, brand, people, expected in cases:
            with patch.object(daily_research.requests, "get", return_value=Page(html)):
                self.assertEqual(daily_research.site_confirms("https://x.com", brand, people), expected, brand)

    def test_unconfirmed_site_is_left_for_a_human(self):
        treg = FakeTreg(google=[{"url": "https://chicagoventures.com/"}], overview={})
        with patch.object(daily_research, "site_confirms", return_value=False):
            row = daily_research.research("Raised $1-20M", lead("Chicago First Fund I LLC"), treg)
        self.assertEqual(row["website"], "")
        self.assertEqual(row["offer"], "Check by hand")
        self.assertEqual(row["site_status"], "Check by hand")
        self.assertIn("chicagoventures.com", row["pitch_points"])

    def test_budget_stops_calls(self):
        treg = daily_research.Treg("token", 0.0)
        self.assertFalse(treg.available)
        self.assertIsNone(treg.call("anything"))


if __name__ == "__main__":
    unittest.main()
