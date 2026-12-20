import csv
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import build_research_backlog
import daily_research
from pipeline import assess_platform_fund, platform_hosted_fund, reassess_saved_lead, run_pipeline

PERSON = """<relatedPersonInfo><relatedPersonName><firstName>{first}</firstName><lastName>{last}</lastName>
</relatedPersonName><relatedPersonRelationshipList><relationship>{role}</relationship></relatedPersonRelationshipList>
</relatedPersonInfo>"""
DECILE_XML = """<?xml version="1.0"?>
<edgarSubmission>
  <primaryIssuer><yearOfInc><value>{year}</value></yearOfInc></primaryIssuer>
  <relatedPersonsList>{people}</relatedPersonsList>
  <offeringData>
    <industryGroup>
      <industryGroupType>Pooled Investment Fund</industryGroupType>
      <investmentFundInfo><investmentFundType>Venture Capital Fund</investmentFundType></investmentFundInfo>
    </industryGroup>
    <typeOfFiling><dateOfFirstSale><yetToOccur>true</yetToOccur></dateOfFirstSale></typeOfFiling>
  </offeringData>
</edgarSubmission>"""
NO_HISTORY = {
    "checked": True, "found": False, "weak_match": False, "count": 0,
    "reason": "No earlier Form D fund filing matched.", "first_filing_date": "",
    "filing_name": "", "filing_url": "", "matched_identity": "",
}

STAFF = (
    "Decile Start Fund GP, LLC (Executive Officer); Decile Start Fund Management, LLC (Executive Officer); "
    "Gregory Adeodato Ressi di Cervia (Executive Officer, Director); Long Pham (Executive Officer, Director)"
)


def saved_platform_row(name, promoters, **extra):
    row = {
        "name": name,
        "firm_name": "Decile Start Fund",
        "contact_name": "Decile Start Fund GP, LLC",
        "contact_title": "Executive Officer",
        "all_contacts": f"{STAFF}; {promoters}",
        "manager_status_code": "existing_manager",
        "manager_status": "Existing manager",
        "manager_history_reason": "Prior fund filing matched manager name 'Decile Start Fund': ROADSTER CAPITAL, A SERIES OF DECILE START FUND, LP (2025-04-25).",
        "manager_matched_identity": "Decile Start Fund",
        "manager_history_name": "ROADSTER CAPITAL, A SERIES OF DECILE START FUND, LP",
        "issues": "Pooled Investment Fund - Venture Capital Fund",
        "filing_date": "2026-11-02",
        "sec_number": "0002162680-26-000001",
    }
    row.update(extra)
    return row


class PlatformFundTests(unittest.TestCase):
    def test_promoters_are_the_gps(self):
        platform = platform_hosted_fund(
            "Snowball VC, a Series of Decile Start Fund, LP",
            f"{STAFF}; Jonathan Richard Staenberg (Promoter); Ryan Waliany (Promoter)",
        )
        self.assertEqual(platform["firm_name"], "Snowball VC")
        self.assertEqual(platform["gp_names"], ["Jonathan Richard Staenberg", "Ryan Waliany"])

    def test_person_listed_before_their_llc(self):
        platform = platform_hosted_fund(
            "Fay Ventures, a Series of Decile Start Fund, LP",
            f"{STAFF}; Kapamed Consulting LLC (Promoter); Fehmida Kapadia (Promoter)",
        )
        self.assertEqual(platform["gp_names"][0], "Fehmida Kapadia")

    def test_deal_spv_is_not_a_platform_fund(self):
        self.assertIsNone(platform_hosted_fund("Geek Ventures Li SPV, a series of Decile SPV, LLC", STAFF))
        self.assertIsNone(platform_hosted_fund("Syntropy Ventures Fund I, LP", STAFF))

    def test_saved_row_judged_by_platform_name_becomes_likely_new(self):
        row = reassess_saved_lead(saved_platform_row(
            "Angulate Ventures, a Series of Decile Start Fund, LP", "Choong Sohn (Promoter)"))
        self.assertEqual(row["manager_status_code"], "likely_new")
        self.assertEqual(row["firm_name"], "Angulate Ventures")
        self.assertEqual(row["contact_name"], "Choong Sohn")
        self.assertIn("incomplete", row["manager_history_reason"])  # queued for a GP history re-check

    def test_saved_row_matched_on_the_gp_stays_existing(self):
        row = reassess_saved_lead(saved_platform_row(
            "Basal Capital II, a Series of Decile Start Fund, LP", "Nathan Maton (Promoter)",
            manager_matched_identity="Nathan Maton",
            manager_history_name="BASAL CAPITAL, A SERIES OF DECILE START FUND, LP",
            manager_history_reason="Prior fund filing matched person 'Nathan Maton': BASAL CAPITAL (2025-01-01).",
        ))
        self.assertEqual(row["manager_status_code"], "existing_manager")

    def test_follow_on_platform_fund_is_existing(self):
        platform = platform_hosted_fund("Gate34 Fund II, a Series of Decile Start Fund, LP", "Teemu Ruuska (Promoter)")
        verdict = assess_platform_fund(platform, "Fund II", {"found": False, "checked": True})
        self.assertEqual(verdict["manager_status_code"], "existing_manager")

    def test_daily_research_queues_platform_funds(self):
        lead = reassess_saved_lead(saved_platform_row(
            "Snowball VC, a Series of Decile Start Fund, LP", "Ryan Waliany (Promoter)"))
        queue = daily_research.build_queue([lead], set(), datetime(2026, 11, 10))
        self.assertEqual(len(queue), 1)

    def test_backlog_uses_the_fund_name(self):
        name = "Mordecai Seed, a Series of Decile Start Fund, LP"
        row = {"name": name, "firm_name": "Decile Start Fund"}
        self.assertEqual(build_research_backlog.operating_firm_candidate(row), "Mordecai Seed")
        self.assertFalse(build_research_backlog.needs_identity_resolution(row, "Mordecai Seed"))


    @patch("pipeline.discover_domain", return_value="")
    @patch("pipeline.find_manager_history", return_value=NO_HISTORY)
    @patch("pipeline.fetch_form_d_xml")
    @patch("pipeline.search_form_d_filings")
    def test_new_filing_searches_only_the_fund_and_its_gp(self, search_mock, fetch_mock, history_mock, _domain):
        search_mock.return_value = [{
            "name": "Angulate Ventures, a Series of Decile Start Fund, LP", "cik": "0002166205",
            "adsh": "d-1", "xml_filename": "primary_doc.xml",
            "filing_date": datetime.now().strftime("%Y-%m-%d"), "form_type": "D", "biz_locations": [],
        }]
        people = "".join([
            PERSON.format(first="-", last="Decile Start Fund GP, LLC", role="Executive Officer"),
            PERSON.format(first="Long", last="Pham", role="Executive Officer"),
            PERSON.format(first="Choong", last="Sohn", role="Promoter"),
        ])
        fetch_mock.return_value = DECILE_XML.format(year=datetime.now().year, people=people)
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "leads.csv")
            run_pipeline(output_file=output, logger=lambda _m: None)
            with open(output, encoding="utf-8") as f:
                rows = list(csv.DictReader(f))

        filing_arg, clean_name, info = history_mock.call_args.args[:3]
        self.assertEqual(filing_arg["name"], "Angulate Ventures")
        self.assertEqual(clean_name, "Angulate Ventures")
        self.assertEqual(info["related_people"], ["Choong Sohn (Promoter)"])
        self.assertEqual(info["phone"], "")
        self.assertEqual(rows[0]["manager_status_code"], "likely_new")
        self.assertEqual(rows[0]["firm_name"], "Angulate Ventures")
        self.assertEqual(rows[0]["contact_name"], "Choong Sohn")


if __name__ == "__main__":
    unittest.main()
