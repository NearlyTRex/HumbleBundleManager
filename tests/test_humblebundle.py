# -*- coding: utf-8 -*-
# Runs the manager against a local server that answers like Humble Bundle's site.
# Run with: python -m unittest discover tests

import contextlib
import hashlib
import http.server
import io
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import humblebundle
import humblesite

SESSION = ("ory_session_test", "secret")
INSTALLER = b"installer contents"
LIST_ID = "60aa"
SIGN_ID = "40bb"
LOGIN = (b'1b:E{"digest":"NEXT_REDIRECT;replace;https://auth.humblebundle.com'
         b'/self-service/login/browser?return_to=x;307;"}\n')


def flight(*rows):
    return "".join("%x:%s\n" % (i, json.dumps(row)) for i, row in enumerate(rows)).encode()


def item(key, name, purchase, kind=humblesite.DOWNLOAD_TYPE):
    return {"id": key, "title": name.title(), "type": kind, "contentId": name,
            "productEntitlementId": purchase}


def entitlement(key, *files, **extra):
    return dict({"id": key, "title": key, "type": humblesite.DOWNLOAD_TYPE, "signedUrls": "$undefined",
        "downloads": [{"key": "file_%s" % platform, "platform": platform, "downloadStruct": [{
            "name": "Download", "arch": None, "fileSize": 2048, "size": None, "sha1": None,
            "md5": hashlib.md5(INSTALLER).hexdigest(), "timestamp": 1700000000,
            "url": {"web": filename, "bittorrent": None}}]} for platform, filename in files]}, **extra)


def purchase_page(title, *entitlements):
    return flight(["$", "$L59", None, {"userLibraryItem": {
        "title": title, "entitlements": {"keys": [], "downloads": list(entitlements)}}}])


class FakeSite(http.server.BaseHTTPRequestHandler):

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.answer()

    def do_POST(self):
        self.answer(self.rfile.read(int(self.headers["Content-Length"])))

    def answer(self, body=None):
        site = self.server
        action = self.headers.get("Next-Action")
        site.requests.append((self.command, self.path, action))
        status, content = 200, b""
        if self.path in site.failures and site.failures[self.path]:
            status = site.failures[self.path].pop()
        elif self.path.startswith("/_next/"):
            content = site.scripts[self.path]
        elif self.path.startswith("/cdn/"):
            content = INSTALLER
        elif not site.signed_in:
            content = LOGIN
        elif action == LIST_ID:
            page = int(body.split(b'name="_1_page"\r\n\r\n')[1].split(b"\r\n")[0])
            limit = int(body.split(b'name="_1_limit"\r\n\r\n')[1].split(b"\r\n")[0])
            content = flight({"a": "$@1"}, {
                "results": site.items[(page - 1) * limit:page * limit],
                "pagination": {"totalDocs": len(site.items)}, "success": True})
        elif action == SIGN_ID:
            key = json.loads(body)[0][0]
            content = flight({"a": "$@1"}, {"ok": True, "data": {"signedUrls": {"machine": {"file_windows": {
                name: "https://signed/%s/%s" % (key, name) for name in site.signable}}}}})
        elif self.headers.get("RSC"):
            content = site.purchases[self.path.rsplit("/", 1)[1]]
        else:
            content = "".join('<script src="%s"></script>' % path for path in site.scripts).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class ManagerTest(unittest.TestCase):

    def setUp(self):
        self.site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeSite)
        self.site.requests = []
        self.site.failures = {}
        self.site.signed_in = True
        self.site.signable = ["new game.exe"]
        self.site.scripts = {
            "/_next/static/chunks/a.js": b"var nothing;",
            "/_next/static/chunks/b.js": (
                b'(0,a.createServerReference)("40bb",a.callServer,void 0,a.f,"getSignedUrlsForEntitlements");'
                b'(0,a.createServerReference)("60aa",a.callServer,void 0,a.f,"filterUserLibrary");')}
        self.site.items = [
            item("e1", "game", "p1"), item("e2", "soundtrack", "p1"),
            item("k1", "steamgame", "p3", kind="steam"), item("e3", "game", "p2")]
        self.site.purchases = {
            "p1": purchase_page("Bundle One", entitlement("e1", ("windows", "new game.exe")),
                                entitlement("e2", ("audio", "songs.zip")),
                                dict(entitlement("e9"), downloads="$undefined")),
            "p2": purchase_page("Bundle Two", entitlement("e3", ("windows", "old.exe")))}
        threading.Thread(target=self.site.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.site.server_close)
        self.addCleanup(self.site.shutdown)

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        url = "http://127.0.0.1:%d" % self.site.server_port
        for patch in (
            mock.patch.object(humblebundle, "CONFIGDIR", os.path.join(self.temp, "config")),
            mock.patch.object(humblebundle, "COOKIEJAR", os.path.join(self.temp, "config", "cookies.txt")),
            mock.patch.object(humblebundle.HumbleBundle, "url", url),
            mock.patch.object(humblebundle.HumbleBundle, "retry_seconds", 0)):
            patch.start()
            self.addCleanup(patch.stop)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = humblebundle.main(["--auth", "%s=%s" % SESSION] + list(argv))
        return code, out.getvalue()

    def assert_fails(self, message, *argv):
        with self.assertRaises(humblebundle.HumbleBundleError) as caught:
            self.run_main(*argv)
        self.assertIn(message, str(caught.exception))

    def test_lists_games_by_platform(self):
        self.assertEqual(self.run_main("--list", "--platform", "windows"), (None, "game\n"))
        self.assertEqual(self.run_main("--list", "--platform", "audio"), (None, "soundtrack\n"))

    def test_only_purchases_with_files_are_read(self):
        self.run_main("--list")
        self.assertNotIn("/home/library/p3", [path for _, path, _ in self.site.requests])

    def test_a_library_of_many_pages_is_read_whole(self):
        with mock.patch.object(humblebundle.HumbleBundle, "list_limit", 1):
            self.assertEqual(self.run_main("--list", "--platform", "audio")[1], "soundtrack\n")
        self.assertEqual(len([r for r in self.site.requests if r[2] == LIST_ID]), 4)

    def test_shows_a_game_as_the_former_api_did(self):
        game = json.loads(self.run_main("--show", "game", "--json")[1])
        self.assertEqual((game["machine_name"], game["human_name"], game["bundle"]), ("game", "Game", "p1"))
        self.assertEqual(game["downloads"], [{
            "machine_name": "file_windows", "platform": "windows", "download_struct": [{
                "name": "Download", "human_size": "2.0 KB", "file_size": 2048, "timestamp": 1700000000,
                "md5": hashlib.md5(INSTALLER).hexdigest(), "url": {"web": "new game.exe"}}]}])

    def test_shows_in_plain_text(self):
        self.assertIn("Bundle One [p1]", self.run_main("--show", "game")[1])
        self.assertIn("Soundtrack\t[soundtrack]", self.run_main("--show-bundle", "p1")[1])
        self.assertEqual(self.run_main("--list-bundles")[1], "p1\tBundle One\np2\tBundle Two\n")

    def test_the_library_is_cached_until_updated(self):
        self.run_main("--list")
        count = len(self.site.requests)
        self.run_main("--list")
        self.assertEqual(len(self.site.requests), count)
        self.run_main("--update", "--list")
        self.assertEqual(len(self.site.requests), 2 * count)

    def test_a_failed_update_keeps_the_cache(self):
        self.run_main("--list")
        self.site.purchases["p2"] = flight({"other": 1})
        self.assert_fails("site has changed", "--update", "--list")
        self.assertEqual(self.run_main("--list", "--platform", "windows")[1], "game\n")

    def download(self):
        real = humblebundle.HumbleBundle.get

        def get(hb, url, *args):
            if url.startswith("https://signed/"):
                self.signed.append(url)
                url = "/cdn/" + url.rsplit("/", 1)[1].replace(" ", "%20")
            return real(hb, url, *args)
        self.signed = []
        with mock.patch.object(humblebundle.HumbleBundle, "get", get):
            return self.run_main("--download", "game", "--platform", "windows", "--path", self.temp)[0]

    def assert_downloaded(self):
        with open(os.path.join(self.temp, "new game.exe"), "rb") as fd:
            self.assertEqual(fd.read(), INSTALLER)

    def test_downloads_through_the_sign_action(self):
        self.assertIsNone(self.download())
        self.assertEqual(self.signed, ["https://signed/e1/new game.exe"])
        self.assert_downloaded()

    def test_downloads_with_the_links_of_the_page(self):
        self.site.purchases["p1"] = purchase_page("Bundle One", entitlement(
            "e1", ("windows", "new game.exe"), signedUrls={"subproductMachineName": "m", "signedUrls": {
                "m": {"file_windows": {"new game.exe": "https://signed/page/new game.exe"}}}}))
        self.assertIsNone(self.download())
        self.assertEqual(self.signed, ["https://signed/page/new game.exe"])
        self.assert_downloaded()

    def test_downloads_the_files_of_today(self):
        self.site.purchases["p1"] = purchase_page("Bundle One", entitlement("e1", ("windows", "replaced.exe")))
        self.run_main("--list")
        self.site.purchases["p1"] = purchase_page("Bundle One", entitlement("e1", ("windows", "new game.exe")))
        self.assertIsNone(self.download())
        self.assert_downloaded()

    def test_a_file_without_a_link_fails(self):
        self.site.signable = []
        with self.assertRaisesRegex(humblebundle.HumbleBundleError, "no download link"):
            self.download()

    def test_a_rejected_session_says_so(self):
        self.site.signed_in = False
        self.assert_fails("Not signed in", "--list")

    def test_a_missing_action_is_a_changed_site(self):
        self.site.scripts.popitem()
        self.assert_fails("site has changed", "--list")

    def test_a_failing_server_is_tried_again(self):
        self.site.failures["/home/library/p1"] = [503, 503]
        self.assertEqual(self.run_main("--list", "--platform", "windows")[1], "game\n")
        self.site.failures["/home/library/p1"] = [503] * 3
        self.assert_fails("503", "--update", "--list")

    def test_cookies_are_read_from_a_browser_file(self):
        path = os.path.join(self.temp, "cookies.json")
        with open(path, "w") as fd:
            json.dump([{"name": "other", "value": "1"}, {"name": SESSION[0], "value": SESSION[1]}], fd)
        args, _ = humblebundle.parseargs(["--cookies", path])
        self.assertEqual(humblebundle.read_session(args), SESSION)

    def test_unusable_cookies_are_refused(self):
        path = os.path.join(self.temp, "cookies.json")
        for contents in ("not json", "{}", '[{"name": "_simpleauth_sess", "value": "x"}]'):
            with open(path, "w") as fd:
                fd.write(contents)
            with self.assertRaises(humblebundle.HumbleBundleError):
                humblebundle.main(["--cookies", path, "--list"])
        self.assertEqual(self.site.requests, [])

    def test_the_session_is_saved_private_and_replaced(self):
        self.run_main("--list")
        with contextlib.redirect_stdout(io.StringIO()):
            humblebundle.main(["--auth", "ory_session_other=new", "--list"])
        with open(humblebundle.COOKIEJAR) as fd:
            saved = fd.read()
        self.assertIn("ory_session_other", saved)
        self.assertNotIn(SESSION[0], saved)
        self.assertEqual(os.stat(humblebundle.COOKIEJAR).st_mode & 0o777, 0o600)


class PayloadTest(unittest.TestCase):

    def test_text_rows_are_skipped_by_their_size_in_bytes(self):
        text = "caf\u00e9\n1:{}".encode()
        payload = b"0:T%x," % len(text) + text + b'2:{"a":"$undefined","b":"$$5"}\n3:I[1]\n'
        self.assertEqual(list(humblesite.parse_rows(payload)), [{"a": None, "b": "$5"}])

    def test_a_list_that_is_not_authenticated(self):
        payload = flight({"results": [], "pagination": {"totalDocs": 0}, "success": False, "error": "not_authenticated"})
        self.assertEqual(humblesite.parse_list(payload), (None, 0))

    def test_unreadable_answers_are_a_changed_site(self):
        for parser, payload in (
            (humblesite.parse_list, b""),
            (humblesite.parse_list, flight({"results": None, "success": True})),
            (humblesite.parse_list, flight({"results": [], "success": False, "error": "other"})),
            (humblesite.parse_purchase, flight({"userLibraryItem": {"entitlements": "$5"}})),
            (humblesite.parse_purchase, flight({"userLibraryItem": {"entitlements": {"downloads": "$5"}}}))):
            with self.assertRaises(humblesite.SiteChangedError):
                parser(payload)

    def test_the_session_is_found_in_a_cookie_header(self):
        self.assertEqual(humblesite.parse_session("a=1; ory_session_x=y=="), ("ory_session_x", "y=="))
        for text in ("", "ory_session_=1", "ory_session_x=", "token|123|abc"):
            self.assertIsNone(humblesite.parse_session(text))


if __name__ == "__main__":
    unittest.main()
