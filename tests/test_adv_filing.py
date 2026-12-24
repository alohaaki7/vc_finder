import unittest
from unittest import mock

import adv_filing
import daily_research

LABEL = adv_filing.ADDRESS_LABEL
FILING = f"""FORM ADV
 {LABEL}       https://www.linkedin.com/company/example-ventures

 {LABEL}

      https://example-ventures.com/a-long-address
 {LABEL}      https://medium.com/@example
SECTION 1.L. Location of Books and Records
Direct Owners and Executive Officers
FULL LEGAL NAME                           DE/FE/I  Title          Acquired
CITRIN, THEODORE, SARNER                  I        MANAGER AND MEMBER           03/2022               C            Y       N   7555603
O'ROURKE, ANNE-MARIE                      I        CHIEF COMPLIANCE             04/2022               C            Y       N   7555607
EXAMPLE FAMILY TRUST                      DE       MEMBER                       04/2022               C            N       N
MCRAE, JO                                 I        EXAMPLE FAMILY TRUSTEE       04/2022               F            N       N
Schedule D - Miscellaneous
IGNORED, PERSON                           I        MEMBER                       04/2022
"""


class AdvFilingTests(unittest.TestCase):
    def test_reads_every_website_not_only_the_first(self):
        sites, social = adv_filing.read_websites(FILING)
        self.assertEqual(sites, ["https://example-ventures.com/a-long-address"])
        self.assertEqual(social, ["https://www.linkedin.com/company/example-ventures", "https://medium.com/@example"])

    def test_a_missing_address_does_not_swallow_the_next_one(self):
        text = f"{LABEL}\n{LABEL}  https://second.com\n"
        self.assertEqual(adv_filing.read_websites(text)[0], ["https://second.com"])

    def test_a_handle_typed_as_an_address_is_not_a_website(self):
        text = f"{LABEL}  https://www.twitter@example\n{LABEL}  https://example.com\n"
        self.assertEqual(adv_filing.read_websites(text), (["https://example.com"], ["https://www.twitter@example"]))

    def test_names_people_and_leaves_out_trusts_and_trustees(self):
        people = adv_filing.read_people(FILING)
        self.assertEqual([p["name"] for p in people], ["Theodore Citrin", "Anne-Marie O'Rourke", "Jo McRae"])
        self.assertEqual(adv_filing.contact_names(people), ["Theodore Citrin", "Anne-Marie O'Rourke"])


class LeadTests(unittest.TestCase):
    lead = {"crd": "1", "name": "Example", "record_site": "https://www.linkedin.com/company/example", "sec_people": ""}

    def test_filing_website_replaces_the_linkedin_page_from_the_feed(self):
        filing = {"sites": ["https://example.com"], "social": ["https://www.linkedin.com/company/example"],
                  "people": [{"name": "Jo Doe", "title": "Manager", "since": ""}]}
        with mock.patch.object(adv_filing, "read_filing", return_value=filing):
            lead = daily_research.with_filing(self.lead)
        self.assertEqual(lead["record_site"], "https://example.com")
        self.assertEqual(lead["sec_people"], "Jo Doe")

    def test_unreadable_filing_keeps_the_feed_and_does_not_claim_it_is_the_only_site(self):
        treg = daily_research.Treg("", 0)
        lead = {**self.lead, "record_complete": True, "record_name": "SEC adviser record"}
        with mock.patch.object(adv_filing, "read_filing", side_effect=OSError("403")):
            row = daily_research.research("New VC adviser", lead, treg)
        self.assertEqual(row["site_status"], "No site")
        self.assertNotIn("only", row["pitch_points"])


if __name__ == "__main__":
    unittest.main()
