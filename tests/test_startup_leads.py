import unittest
from datetime import date
from unittest.mock import patch

import startup_leads as s
from server import app

FORM_D = """<edgarSubmission><primaryIssuer><entityName>Acme Robotics &amp; Sons, Inc.</entityName>
<city>AUSTIN</city><stateOrCountry>TX</stateOrCountry><issuerPhoneNumber>512-555-0100</issuerPhoneNumber></primaryIssuer>
<firstName>N/A</firstName><lastName>Acme GP, LLC</lastName><firstName>Ada</firstName><lastName>Lovelace</lastName>
<industryGroupType>Other Technology</industryGroupType><totalAmountSold>1500000</totalAmountSold></edgarSubmission>"""


def long_page(extra=""):
    return "<html><head><meta name='viewport' content='x'><meta name='description' content='A clear description of the company'></head>" \
           "<body><h1>Hello</h1>" + "word " * 200 + extra + "</body></html>"


class StartupLeadTests(unittest.TestCase):
    def test_index_keeps_new_form_d_only(self):
        text = ("D                Acme Robotics Inc        1234567     20261223    edgar/data/1234567/0001234567-26-000001.txt\n"
                "D/A              Old Co Inc               7654321     20261223    edgar/data/7654321/0007654321-26-000001.txt\n"
                "DEF 14A          Big Co                   1111111     20261223    edgar/data/1111111/0001111111-26-000001.txt\n")
        rows = s.index_rows(text)
        self.assertEqual([r["company"] for r in rows], ["Acme Robotics Inc"])
        self.assertEqual(rows[0]["filed"], "2026-12-23")
        self.assertEqual(rows[0]["accession"], "0001234567-26-000001")

    def test_form_d_details(self):
        filing = s.parse_form_d(FORM_D)
        self.assertEqual(filing["company"], "Acme Robotics & Sons, Inc.")
        self.assertEqual(filing["people"], ["Ada Lovelace"])
        self.assertEqual(filing["raised"], 1_500_000)
        self.assertTrue(s.is_startup(filing))

    def test_funds_small_raises_and_foreign_companies_are_left_out(self):
        filing = s.parse_form_d(FORM_D)
        for change in ({"company": "Acme Fund I LP"}, {"industry": "Pooled Investment Fund"}, {"raised": 50_000},
                       {"raised": 90_000_000}, {"state": "E9"}):
            self.assertFalse(s.is_startup({**filing, **change}), change)

    def test_domains_come_from_the_name_without_legal_words(self):
        self.assertIn("acmerobotics.com", s.candidate_domains("Acme Robotics, Inc."))
        self.assertEqual(s.candidate_domains("AB Inc"), [])

    def test_a_common_word_needs_a_person_or_city_to_match(self):
        filing = {"company": "Vanta Inc.", "city": "Austin", "people": ["Ada Lovelace"]}
        self.assertEqual(s.match_level(filing, "vanta.com", long_page("Vanta SAP")), "")
        self.assertEqual(s.match_level(filing, "vanta.com", long_page("Vanta, founded by Ada Lovelace")), "confirmed")

    def test_page_faults(self):
        self.assertEqual(s.judge_page(200, "<body>acme.com We're under construction. Please check back.</body>")[0], "Not live yet")
        self.assertEqual(s.judge_page(200, "<body><h1>Acme</h1></body>")[0], "Nearly empty")
        self.assertEqual(s.judge_page(200, "<body><div id='root'></div></body>")[0], "Check by eye")
        self.assertEqual(s.judge_page(200, "<body>Just a moment...</body>")[0], "Check by eye")
        self.assertEqual(s.judge_page(200, long_page()), ("Works", []))
        status, faults = s.judge_page(200, long_page("<a href='mailto:info@mysite.com'>Email</a>"))
        self.assertEqual(status, "Has faults")
        self.assertIn("template", faults[0])

    def test_company_page_on_a_social_network_is_not_a_fault(self):
        self.assertEqual(s.judge_page(200, long_page("<a href='https://www.linkedin.com/company/acme'>in</a>"))[0], "Works")

    def test_old_footer_year(self):
        year = date.today().year
        self.assertEqual(s.judge_page(200, long_page(f"© {year}"))[0], "Works")
        self.assertIn(str(year - 5), s.judge_page(200, long_page(f"© {year - 5}"))[1][0])

    def test_copyright_range_uses_the_latest_year(self):
        self.assertEqual(s.judge_page(200, long_page(f"© 2001-{date.today().year} Acme"))[0], "Works")

    def test_wrong_and_parked_addresses_are_skipped(self):
        filing = {"company": "Acme Robotics Inc", "city": "Austin", "people": ["Ada Lovelace"]}
        soon = "<body>acmerobotics.com is under construction</body>"
        pages = {
            "acmerobotics.com": (200, "https://www.atom.com/name/AcmeRobotics", "<body>Acme Robotics</body>"),
            "acmerobotics.ai": (404, "https://acmerobotics.ai/", "<body>Acme Robotics not found</body>"),
            "acmerobotics.io": (200, "https://acmerobotics.io/", "<body></body>"),
            "acmerobotics.co": (200, "https://other.com/", "<body>Acme Robotics</body>"),
            "acmerobotics.health": (200, "https://www.acmerobotics.health/", soon),
        }
        with patch.object(s, "web_get", lambda url: pages.get(url.removeprefix("https://"))):
            found = s.check_website(filing)
        self.assertEqual(found["website"], "https://www.acmerobotics.health/")
        self.assertEqual(found["status"], "Not live yet")

    def test_page_and_api(self):
        client = app.test_client()
        self.assertEqual(client.get("/startups").status_code, 200)
        self.assertIn("rows", client.get("/api/startups").get_json())


if __name__ == "__main__":
    unittest.main()
