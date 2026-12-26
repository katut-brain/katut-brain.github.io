import pathlib
import unittest


class GroqUserAgentTest(unittest.TestCase):
    def test_request_sends_own_user_agent(self):
        src = (pathlib.Path(__file__).parent / "groq_transcribe.py").read_text(encoding="utf-8")
        head = src[src.index("GROQ_URL, data=body"):]
        self.assertIn('"User-Agent": "katut-capture/1.0"', head[:400])


if __name__ == "__main__":
    unittest.main()
