import unittest
from unittest.mock import patch

import vc_leads as v
from server import app


def person(name, title):
    return {"name": name, "title": title}


def lead(**changes):
    return {"id": "1", "firm": "TRENCHES CAPITAL MANAGEMENT LLC", "city": "Phoenix", "people": "Kelvin Beachum",
            "filing_sites": "", **changes}


LONG = "<html><head><meta name='viewport' content='x'><meta name='description' content='A clear description of the firm'></head><body><h1>Firm</h1>" + "word " * 200


class VcLeadTests(unittest.TestCase):
    def test_solo_gp(self):
        gp = person("Ada Lovelace", "Managing")
        self.assertTrue(v.is_solo([gp]))
        self.assertTrue(v.is_solo([gp, person("Bob Rule", "Chief Compliance Officer")]))
        self.assertFalse(v.is_solo([gp, person("Cy Partner", "Managing Partner")]))
        self.assertFalse(v.is_solo([gp, person("Bob Rule", "Cco"), person("Di Sums", "Cfo")]))

    def test_fund_sizes_are_added(self):
        text = "11. Current gross asset value of the private fund:\n     $ 2,000,000\n" * 2
        self.assertEqual(v.fund_size(text), 4_000_000)

    def test_likely_addresses(self):
        domains = v.vc_domains("TRENCHES CAPITAL MANAGEMENT LLC")
        self.assertIn("trenchescapital.com", domains)
        self.assertIn("trenches.vc", domains)

    def test_dead_and_parked_pages(self):
        self.assertEqual(v.judge(404, "<body>Page not found</body>")[0], "Not working")
        self.assertEqual(v.judge(200, "<body>Domain registration has expired.</body>")[0], "Not working")
        self.assertEqual(v.judge(500, "<body>x</body>")[0], "Not working")
        self.assertEqual(v.judge(403, "<body>x</body>")[0], "Check by eye")
        self.assertEqual(v.judge(200, LONG + "</body></html>"), ("Works", []))

    def test_contact_faults(self):
        cases = {"<p>placeholder@example.com</p>": "Made-up", "<p>+1 (555) 555 3584</p>": "Made-up",
                 "<a href='https://www.linkedin.com/company/wix-com'>in</a>": "Social icons",
                 "<a href='mailto:infoinfo@firm.com'>info@firm.com</a>": "writes to infoinfo@firm.com",
                 "<p>[email protected]</p>": "instead of an address", "<p>Copyright © 2025 COMING SOON - All Rights Reserved.</p>": "copyright line"}
        for source, expected in cases.items():
            faults = v.contact_faults(source)
            self.assertEqual(len(faults), 1, source)
            self.assertIn(expected, faults[0])

    def test_email_links_that_reach_nobody(self):
        with patch.object(v, "domain_exists", side_effect=lambda host: host != "firm.om"):
            for target in ("info@firm.om", "company@domain.com", "info@45.32.113.33", "infoinfo@firm.com"):
                self.assertTrue(v.wrong_inbox("info@firm.com", target), target)
            for target in ("info@firm.com", "hello@firm.com", "info@firm.vc"):
                self.assertFalse(v.wrong_inbox("info@firm.com", target), target)

    def test_normal_contacts_are_not_faults(self):
        for source in ("<a href='mailto:Info@Firm.com?subject=Hi'>info@firm.com</a>", "<a href='mailto:info@firm.com'>Email us</a>", "<a href='mailto:hello@firm.com'>info@firm.com</a>",
                       "<a href='https://www.linkedin.com/company/real-firm'>in</a>",
                       "<a class='__cf_email__' data-cfemail='ab'>[email&#160;protected]</a>"):
            self.assertEqual(v.contact_faults(source), [], source)

    def test_a_firm_that_moved_is_not_called_broken(self):
        page = (200, "https://trenchescapital.com/", LONG + " Trenches Capital Phoenix Beachum</body></html>")
        with patch.object(v, "open_site", return_value=(404, "https://old.com/", "")), \
             patch.object(v.s, "web_get", side_effect=lambda url, timeout=9: page if url == "https://trenchescapital.com" else None):
            result = v.check(lead(filing_sites="https://old.com"))
        self.assertEqual(result["status"], "Works")
        self.assertEqual(result["website_match"], "confirmed")
        self.assertIn("old.com", result["faults"])

    def test_a_short_name_is_enough_on_a_vc_address(self):
        page = "<title>Worldbuild</title><body>A thesis-driven investment firm.</body>"
        firm = lead(firm="WORLDBUILD VENTURES MANAGEMENT, LLC", city="", people="Sumeet Singh")
        self.assertIn("worldbuild.vc", v.vc_domains(firm["firm"]))
        self.assertEqual(v.match_vc(firm, "worldbuild.vc", page), "name")
        self.assertEqual(v.match_vc(firm, "worldbuild.xyz", page), "")
        lender = "<title>Trifecta Capital</title><body>Business and personal lending.</body>"
        self.assertEqual(v.match_vc(lead(firm="TRIFECTA CAPITAL LLC"), "trifectacapital.co", lender), "")
        crypto = "<body>Trenches Fund. A DeFi fund that invests deep in the trenches.</body>"
        self.assertEqual(v.match_vc(lead(), "trenches.fund", crypto), "")

    def test_a_moved_inner_page_falls_back_to_the_homepage(self):
        pages = {"https://firm.com/old": (404, "https://firm.com/old", ""), "https://firm.com": (200, "https://firm.com/", "home")}
        with patch.object(v, "visit", side_effect=pages.get):
            self.assertEqual(v.open_site("https://firm.com/old")[2], "home")

    def test_no_website(self):
        with patch.object(v.s, "web_get", return_value=None):
            self.assertEqual(v.check(lead())["status"], "No website found")

    def test_copied_filings(self):
        rows = [{"fund_size": "12345678"}] * 4 + [{"fund_size": "10000000"}] * 5 + [{"fund_size": ""}] * 5
        self.assertEqual(v.shell_amounts(rows), {"12345678"})

    def test_first_funds_need_one_named_person(self):
        base = {"crd": "9", "name": "Boma Capital Fund I, LP", "all_contacts": "Monde Nkosi (Executive Officer)", "manager_status_code": "likely_new",
                "fund_stage": "Fund I", "city": "AUSTIN", "state": "TX", "country": "United States", "filing_date": "2026-09-14", "phone": "",
                "filing_url": "", "amount_sold": "$3M", "fund_size": "$5M"}
        rows = [base, {**base, "all_contacts": "A B (Director); C D (Director)"}, {**base, "all_contacts": "Boma GP LLC (Promoter)"},
                {**base, "manager_status_code": "existing_manager"}]
        with patch.object(v.s, "read_rows", return_value=rows):
            found = v.new_fund_rows()
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["firm"], found[0]["people"], found[0]["fund_size"]), ("Boma Capital", "Monde Nkosi", "3000000"))

    def test_score_needs_a_fault_a_person_and_a_route(self):
        row = {"status": "Not working", "people": "Ada Lovelace", "email": "ada@firm.com", "phone": "", "faults": "", "fund_size": "50000000",
               "registered": "2026-12-01", "solo_gp": "yes"}
        today = v.date(2026, 12, 25)
        self.assertEqual(v.score(row, today), 100)
        for change in ({"status": "Works"}, {"people": ""}, {"email": ""}, {"skip": "copied filing"}):
            self.assertEqual(v.score({**row, **change}, today), 0, change)
        self.assertLess(v.score({**row, "registered": "2015-01-01"}, today), 80)

    def test_page_and_data(self):
        client = app.test_client()
        self.assertEqual(client.get("/vcs").status_code, 200)
        rows = client.get("/api/vcs").get_json()["rows"]
        self.assertTrue(all("skip" not in row for row in rows))


if __name__ == "__main__":
    unittest.main()
