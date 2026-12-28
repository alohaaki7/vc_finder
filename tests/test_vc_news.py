import unittest
from datetime import date
from unittest.mock import Mock, patch

import daily_research
import vc_leads
import vc_news as n

TODAY = date(2026, 12, 28)


def story(title, snippet="", when="2026-12-16T00:00:00Z"):
    return n.read_story({"title": title, "snippet": snippet, "date": when, "url": "https://news.example/a"}, "Europe", TODAY)


class VcNewsTests(unittest.TestCase):
    def test_new_firms_are_read_from_headlines(self):
        cases = {
            "Abu Dhabi’s Iliad Partners closes debut VC fund at USD 33.4mn": ("Iliad Partners", ""),
            "Soso Sazesh launches Substance, a solo-GP fund expected to reach $15M": ("Substance", "Soso Sazesh"),
            "Former Lux Capital partner Deena Shakir targets $100M for debut AI fund Consequential Ventures": ("Consequential Ventures", "Deena Shakir"),
            "Deena Shakir leaves Lux Capital to launch Consequential Ventures, targeting a $100M fund": ("Consequential Ventures", "Deena Shakir"),
            "Venture capitalist Swapna Gupta is leaving Avaana Capital to launch her own fund": ("Swapna Gupta’s new fund", "Swapna Gupta"),
            "Venture Veteran Yvonne Bajela Launches Evertrue Capital With $17M First Fund": ("Evertrue Capital", ""),
            "Singapore-based NeoSci Ventures closes SGD 70M first tranche of debut biotech fund": ("NeoSci Ventures", ""),
        }
        for title, expected in cases.items():
            row = story(title)
            self.assertEqual((row["firm"], row["person"]), expected, title)

    def test_old_firms_old_news_and_lists_are_left_out(self):
        self.assertIsNone(story("Porsche Ventures completes first close of Fund II to back startups"))
        self.assertIsNone(story("Dawn Capital scraps plans for its next venture fund"))
        self.assertIsNone(story("New venture capital and private equity funds, 2026"))
        self.assertIsNone(story("Singapore Venture Capital Firm Targets US$100 Million First Fund"))
        self.assertIsNone(story("Iliad Partners closes debut VC fund", when="2026-01-05"))
        self.assertIsNone(story("Iliad Partners closes debut VC fund", when=""))

    def test_website_linked_in_the_article(self):
        row = story("Proximity Capital closes first fund for startups", "VC firm [**Proximity Capital**](https://www.proximitycapital.it/) has")
        self.assertEqual(row["site"], "https://www.proximitycapital.it/")

    def test_two_stories_make_one_firm(self):
        rows = n.merge([], [story("Deena Shakir goes solo with Consequential, a $100M AI venture fund"),
                            story("Deena Shakir leaves Lux Capital to launch Consequential Ventures")], TODAY)
        self.assertEqual(len(rows), 1)

    def test_only_free_searches_are_made(self):
        self.assertTrue(n.SEARCH_URL.endswith(":free"))
        self.assertLessEqual(len(n.SEARCHES), 30)
        with patch.object(n.requests, "post", return_value=Mock(status_code=402)) as post:
            self.assertIsNone(n.search("x", "token"))
        self.assertEqual(post.call_count, 1)

    def test_news_rows_skip_firms_already_filed(self):
        rows = [story("Abu Dhabi’s Iliad Partners closes debut VC fund at USD 33.4mn")]
        with patch.object(n, "read_rows", return_value=rows):
            self.assertEqual(vc_leads.news_rows([{"firm": "ILIAD PARTNERS MANAGEMENT LLC"}]), [])
            found = vc_leads.news_rows([])
        self.assertEqual((found[0]["fund_size"], found[0]["source"]), ("33400000", "News"))
        self.assertIn("iliad-partners.com", vc_leads.vc_domains("Iliad Partners"))
        page = "<title>Evertrue</title><body>At Evertrue Capital, we back founders first.</body>"
        self.assertEqual(vc_leads.match_vc({**found[0], "firm": "Evertrue Capital"}, "evertrue.capital", page), "name")


    def test_only_dollar_amounts_become_a_size(self):
        for amount, expected in {"US$100 Million": 100_000_000, "$17m": 17_000_000, "USD 33.4mn": 33_400_000, "S$70 million": 0, "€40m": 0}.items():
            self.assertEqual(vc_leads.news_dollars(amount), expected, amount)


class FreeSearchTests(unittest.TestCase):
    def reply(self, status):
        return Mock(status_code=status, headers={}, json=lambda: {"output": {"results": [{"url": "https://a.vc"}]}})

    def test_google_uses_free_searches_first_and_works_with_no_balance(self):
        treg = daily_research.Treg("token", 0.10)
        treg.out_of_money = True
        with patch.object(daily_research.requests, "request", return_value=self.reply(200)) as sent:
            self.assertEqual(len(treg.google("x")), 1)
        self.assertTrue(sent.call_args.args[1].endswith(":free"))

    def test_search_stops_when_free_and_paid_are_both_gone(self):
        treg = daily_research.Treg("token", 0.10)
        with patch.object(daily_research.requests, "request", return_value=self.reply(402)) as sent:
            self.assertIsNone(treg.google("x"))
            self.assertIsNone(treg.google("y"))
        self.assertEqual(sent.call_count, 2)
        self.assertFalse(treg.available)


if __name__ == "__main__":
    unittest.main()
