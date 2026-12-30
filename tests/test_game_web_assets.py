"""Asset smoke tests. Optional local browser test uses a mocked API, not Telegram."""
import shutil
import subprocess
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "adkiller" / "game_web"


class WebAssetsTests(unittest.TestCase):
    def test_real_assets(self):
        html = (WEB / "index.html").read_text()
        self.assertIn('src="app.js?v=5"', html)
        self.assertIn('href="style.css?v=2"', html)
        self.assertIn('https://telegram.org/js/telegram-web-app.js', html)
        app = (WEB / "app.js").read_text()
        self.assertIn('X-Telegram-Init-Data', app)
        self.assertIn('revision:room.revision', app)
        self.assertIn('action.cards=[...selected]', app)
        self.assertNotIn("innerHTML", app)
        for kind in ("landlord", "sichuan", "guangdong", "guandan", "paodekuai", "tractor"):
            self.assertIn(kind, app)

    @unittest.skipUnless(shutil.which("node"), "Node not installed")
    def test_javascript_parses(self):
        subprocess.run(["node", "--check", str(WEB / "app.js")], check=True)

    @unittest.skipUnless(shutil.which("node"), "Node not installed")
    def test_mock_dom_contract(self):
        subprocess.run(["node", str(Path(__file__).with_name("game_web_dom.cjs"))], check=True)


if __name__ == "__main__":
    unittest.main()
