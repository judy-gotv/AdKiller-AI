"""Static contract and syntax checks for the shared World Mini App shell."""
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import unittest

WEB = Path(__file__).resolve().parents[1] / "adkiller" / "game_web"
KINDS = ("farm", "beast", "chess", "planet", "island", "friendfarm", "parking", "charging")


class Document(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.scripts = []
        self.styles = []
        self.ids = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "script":
            self.scripts.append(attrs)
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.styles.append(attrs["href"])


class WorldUiAssets(unittest.TestCase):
    def setUp(self):
        self.html = (WEB / "worlds.html").read_text(encoding="utf8")
        self.js = (WEB / "worlds.js").read_text(encoding="utf8")
        self.css = (WEB / "worlds.css").read_text(encoding="utf8")
        self.doc = Document(self.html)

    def test_shell_loads_shared_registry_before_every_renderer(self):
        self.assertEqual(self.doc.scripts[0]["src"], "https://telegram.org/js/telegram-web-app.js")
        self.assertIn("async", self.doc.scripts[0])
        self.assertNotIn("defer", self.doc.scripts[0])
        self.assertEqual([s["src"] for s in self.doc.scripts[1:]],
                         ["../invite.js?v=7","worlds.js?v=7"] + [f"world_{kind}.js?v=7" for kind in KINDS])
        self.assertTrue(all("defer" in s for s in self.doc.scripts[1:]))
        self.assertEqual(self.doc.styles,
                         ["worlds.css?v=7"] + [f"world_{kind}.css?v=7" for kind in KINDS])
        self.assertEqual(len(set(self.doc.ids)), len(self.doc.ids))
        self.assertTrue(set(("boot", "gate", "lobby", "game", "world-list", "world-content", "notice",
                             "connection-text", "world-back", "world-refresh", "gate-retry")) <= set(self.doc.ids))
        self.assertIn("window.AdkillerWorlds = Object.create(null)", self.js)
        self.assertIn('document.addEventListener("DOMContentLoaded",start', self.js)

    def test_auth_and_action_contract(self):
        self.assertIn('new URL("../api",location.href)', self.js)
        self.assertIn("endpoint.origin!==location.origin", self.js)
        self.assertIn('launch.getAll("tgWebAppData")', self.js)
        self.assertIn('"X-Telegram-Init-Data":initData', self.js)
        self.assertIn('body:JSON.stringify({op,chat_id:chatId,...fields})', self.js)
        self.assertIn('run("world_action",{kind,action:payload})', self.js)
        self.assertIn("renderer(root,data.state,payload=>send(kind,payload),data)", self.js)
        self.assertIn("busy||uncertain||blocked", self.js)
        self.assertIn("if(started)return", self.js)
        self.assertIn("document.hidden", self.js)
        self.assertIn("retryAfterUntil", self.js)
        self.assertNotIn("localStorage", self.js)
        self.assertNotIn("sessionStorage", self.js)
        self.assertNotIn("innerHTML", self.js)
        self.assertNotIn("console.", self.js)
        self.assertIn("@media(max-width:520px)", self.css)
        self.assertIn("prefers-reduced-motion", self.css)
        for kind in KINDS:
            self.assertIn(f".world-card-art.{kind}", self.css)

    @unittest.skipUnless(shutil.which("node"), "Node not installed")
    def test_javascript_syntax(self):
        subprocess.run(["node", "--check", str(WEB / "worlds.js")], check=True)


if __name__ == "__main__":
    unittest.main()
