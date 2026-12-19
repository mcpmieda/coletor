"""The direct Edge control: the private pipe's messages and the saved session's cookies. What only a
real Edge can show (navigation, the request gate, popups) is in scripts/check_manual_browser.py."""
import asyncio
import json
import os
import unittest

from coletor.edge import Edge, EdgeError, _cookie_in, _cookie_out


class PipeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.edge = Edge()
        self.edge._loop = asyncio.get_running_loop()
        self.answers, self.browser = os.pipe()  # What the Edge would write, and where this side reads it.
        commands, self.edge._write = os.pipe()
        self.sent = os.fdopen(commands, "rb", buffering=0)
        self.addCleanup(self.sent.close)
        self.reader = asyncio.to_thread(self.edge._read, self.answers)

    def reply(self, *parts):
        for part in parts: os.write(self.browser, part)

    async def test_an_answer_reaches_its_command_whatever_the_pieces_it_comes_in(self):
        reading = asyncio.ensure_future(self.reader)
        asking = asyncio.ensure_future(self.edge.send("Browser.getVersion"))
        await asyncio.sleep(0.05)
        command = json.loads(self.sent.read(4096).rstrip(b"\0"))
        self.assertEqual((command["id"], command["method"]), (1, "Browser.getVersion"))
        events = []
        self.edge._listeners.append(lambda method, params, session: events.append((method, params, session)))
        # An event and the answer, the answer cut in two and the last message still without its end.
        whole = json.dumps({"id": 1, "result": {"product": "Edg/1.2"}}).encode()
        self.reply(json.dumps({"method": "Target.targetCreated", "params": {"a": 1}, "sessionId": "s"}).encode() + b"\0" + whole[:9])
        self.reply(whole[9:] + b"\0" + b'{"method":"Late"')
        self.assertEqual(await asyncio.wait_for(asking, 2), {"product": "Edg/1.2"})
        self.assertEqual(events, [("Target.targetCreated", {"a": 1}, "s")])
        os.close(self.browser)
        await asyncio.wait_for(reading, 2)

    async def test_the_edge_s_own_error_and_its_end_fail_the_commands_that_wait(self):
        reading = asyncio.ensure_future(self.reader)
        refused = asyncio.ensure_future(self.edge.send("Page.navigate", {"url": "x"}, "session"))
        waiting = asyncio.ensure_future(self.edge.send("Runtime.evaluate"))
        await asyncio.sleep(0.05)
        self.assertEqual(json.loads(self.sent.read(4096).split(b"\0")[0])["sessionId"], "session")
        self.reply(json.dumps({"id": 1, "error": {"message": "Cannot navigate to invalid URL"}}).encode() + b"\0")
        with self.assertRaisesRegex(EdgeError, "Cannot navigate"): await asyncio.wait_for(refused, 2)
        os.close(self.browser)  # The Edge ended.
        with self.assertRaisesRegex(EdgeError, "edge_closed"): await asyncio.wait_for(waiting, 2)
        await asyncio.wait_for(reading, 2)
        with self.assertRaisesRegex(EdgeError, "edge_closed"): await self.edge.send("Browser.close")


class CookieTests(unittest.TestCase):
    def test_a_saved_session_s_cookies_go_back_as_they_came(self):
        kept = {"name": "PHPSESSID", "value": "synthetic", "domain": "www.smecel.com.br", "path": "/", "expires": 1900000000.5,
                "size": 18, "httpOnly": True, "secure": True, "session": False, "sameSite": "Strict", "priority": "Medium"}
        saved = _cookie_out(kept)
        self.assertEqual(saved, {"name": "PHPSESSID", "value": "synthetic", "domain": "www.smecel.com.br", "path": "/",
                                 "expires": 1900000000.5, "httpOnly": True, "secure": True, "sameSite": "Strict"})
        self.assertEqual(_cookie_in(saved), saved)
        # A cookie of the browsing session has no date: none is invented for it, going or coming.
        session = _cookie_out({**kept, "session": True, "expires": -1})
        self.assertEqual(session["expires"], -1)
        self.assertNotIn("expires", _cookie_in(session))
        self.assertEqual(_cookie_out({k: v for k, v in kept.items() if k != "sameSite"})["sameSite"], "Lax")


if __name__ == "__main__":
    unittest.main()
