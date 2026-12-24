#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# humblebundle - Manager for Humble Bundle games and bundles
#
#    Copyright (C) 2014 Rodrigo Silva (MestreLion) <linux@rodrigosilva.com>
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation, either version 3 of the License, or
#    (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU General Public License for more details.
#
#    You should have received a copy of the GNU General Public License
#    along with this program. See <http://www.gnu.org/licenses/gpl.html>

# TODO:
# - INI-format config file for non-auth settings like arch-pref, debug level
# - Log to file, with debug or info level
# - Add --clear-cache, --clear-credentials, --clear-data, and --purge

import os
import os.path as osp
import sys
import re
import json
import logging
import argparse
import time
import subprocess
import shlex
import shutil

import http.cookiejar as cookielib
from multiprocessing.pool import ThreadPool
from urllib.parse import quote, urlsplit

# Debian/Ubuntu: python[3]-xdg
# PyPI: pyxdg
import xdg.BaseDirectory as xdg

import httpbot
import humblesite


log = logging.getLogger(__name__)


# Defaults are suitable for usage as a library (imported module)
# They're changed when used as a script to adjust for __name__
APPNAME   = __name__
DATADIR   = osp.dirname(osp.realpath(__file__))
CONFIGDIR = osp.join(xdg.xdg_config_home, APPNAME)
CACHEDIR  = osp.join(xdg.xdg_cache_home, APPNAME)
COOKIEJAR = osp.join(CONFIGDIR, "cookies.txt")


class HumbleBundleError(Exception):
    pass

class HumbleBundle(httpbot.HttpBot):

    name = "Humble Bundle"
    url = "https://www.humblebundle.com"
    auth_host = "auth.humblebundle.com"

    # Sent with every request, as the site refuses Python's default
    user_agent = "humblebundle-manager"

    # Humble's sessions last 90 days
    session_seconds = 90 * 24 * 60 * 60

    # Library items to ask for in each request, and purchases read at a time
    list_limit = 1000
    workers = 4

    # Attempts at a request that the server fails, and the wait between them
    attempts = 3
    retry_seconds = 2

    def __init__(self, auth=None, datadir=None, configdir=None, cachedir=None,
                 cookiejar=None, debug=False, update=False):
        """ auth is the (name, value) of a session cookie. If not set, the one
            from the last usage is used
        """
        self.datadir   = datadir   or DATADIR
        self.configdir = configdir or CONFIGDIR
        self.cachedir  = cachedir  or CACHEDIR

        if not os.path.isdir(self.configdir):
            # Create the config dir as xdg would. Let exceptions bubble up
            os.makedirs(self.configdir, 0o700)

        self.cookiejar = cookielib.MozillaCookieJar(filename=(cookiejar or
                                                              COOKIEJAR))
        try:
            self.cookiejar.load()
        except (IOError, cookielib.LoadError) as e:
            log.info('Could not read cookies: %s', e)

        if auth:
            self._set_session(*auth)

        super(HumbleBundle, self).__init__(self.url,
                                           tag=self.user_agent,
                                           cookiejar=self.cookiejar,
                                           debug=debug)

        # "purchases" in the website. May be non-bundle like Store Purchases
        self.bundles = {}
        # "subproducts" in json. May be not a game, like Soundtracks and eBooks
        self.games   = {}

        # Load bundles and games
        if update:
            self.update()
            return
        try:
            with open(osp.join(self.configdir, "bundles.json")) as fp1:
                with open(osp.join(self.configdir, "games.json")) as fp2:
                    self.bundles = json.load(fp1)
                    self.games   = json.load(fp2)
                    log.info("Loaded %d games from %d bundles",
                             len(self.games),
                             len(self.bundles))
            self._merge()
        except IOError:
            self.update()


    def _set_session(self, name, value):
        log.info("Injecting session cookie")
        for cookie in list(self.cookiejar):
            if humblesite.is_session_name(cookie.name):
                self.cookiejar.clear(cookie.domain, cookie.path, cookie.name)
        self.cookiejar.set_cookie(cookielib.Cookie(
            version = 0,
            name = name,
            value = value,
            port = None,
            port_specified = False,
            domain = ".humblebundle.com",
            domain_specified = True,
            domain_initial_dot = True,
            path = '/',
            path_specified = True,
            secure = True,
            expires = int(time.time()) + self.session_seconds,
            discard = False,
            comment = None,
            comment_url = None,
            rest = {}))
        self._save_cookies()


    def _save_cookies(self):
        log.debug("Saving cookies to '%s'", self.cookiejar.filename)
        try:
            # Create it private, as it holds the session
            os.close(os.open(self.cookiejar.filename, os.O_WRONLY | os.O_CREAT, 0o600))
            os.chmod(self.cookiejar.filename, 0o600)
            self.cookiejar.save()
        except IOError as e:
            log.error("Error saving cookies: %s", e)


    def _merge(self):
        # Merge extras
        extras = osp.join(self.datadir, "extras.json")
        log.debug("Merging extras from %s", extras)
        try:
            with open(extras) as fp:
                games = json.load(fp)
            self.games.update(games)
        except (IOError, ValueError) as e:
            log.warning("Error merging extras: %s", e)

        # Merge install instructions
        self.gamedata = osp.join(self.datadir, "gamedata.json")
        log.debug("Merging games install data from %s", self.gamedata)
        try:
            with open(self.gamedata) as fp:
                games = json.load(fp)
            for game in self.games:
                self.games[game].update(games.get(game, {}))
        except (IOError, ValueError) as e:
            log.warning("Error merging games install data: %s", e)


    def update(self):
        '''Fetch all bundles and games from the server, rebuilding the cache'''
        log.info("Retrieving library from '%s%s'", self.url, humblesite.LIBRARY_PATH)
        items = {item.get('id'): item for item in self._list_library()
                 if item.get('type') == humblesite.DOWNLOAD_TYPE}
        purchases = list(dict.fromkeys(item.get('productEntitlementId')
                                       for item in items.values()))
        if not all(purchases) or not all(item.get('contentId') for item in items.values()):
            raise HumbleBundleError(self._site_changed("library items have no id"))

        # Read them all before replacing any data
        with ThreadPool(self.workers) as pool:
            pages = pool.map(self._read_purchase, purchases)

        bundles = {}
        games   = {}
        for purchase, (title, entitlements) in zip(purchases, pages):
            names = set()
            for key, entitlement in entitlements.items():
                if key not in items:
                    log.debug("Not in the library list: '%s'", entitlement.get('title'))
                    continue
                name = items[key]['contentId']
                names.add(name)
                # A game may be in many purchases. Keep the most recent
                games.setdefault(name, {
                    'machine_name': name,
                    'human_name'  : items[key].get('title') or "",
                    'bundle'      : purchase,
                    'entitlement' : key,
                    'downloads'   : self._parse(humblesite.game_downloads, entitlement),
                })
            bundles[purchase] = {
                'machine_name': purchase,
                'human_name'  : title,
                'games'       : sorted(names),
            }

        self.bundles = bundles
        self.games   = games
        log.info("Updated %d games from %d bundles",
                 len(self.games),
                 len(self.bundles))
        self._merge()
        self._save_data()
        self._save_cookies()


    def _site_changed(self, reason):
        return "Humble Bundle's site has changed and cannot be read: %s" % reason


    def _parse(self, parser, *args):
        try:
            return parser(*args)
        except humblesite.SiteChangedError as e:
            raise HumbleBundleError(self._site_changed(e))


    def _rejected(self):
        return HumbleBundleError(
            "Not signed in, or the session expired. Sign in to %s with a browser"
            " and provide its %s... cookie with --auth or --cookies" %
            (self.url, humblesite.SESSION_COOKIE_PREFIX))


    def _fetch(self, path, postdata=None, headers=None):
        '''Content of a page of the site, trying again if the server fails'''
        for attempt in range(1, self.attempts + 1):
            try:
                res = self.get(path, postdata, headers)
                if urlsplit(res.geturl()).hostname == self.auth_host:
                    raise self._rejected()
                return res.read()
            except httpbot.HTTPError as e:
                if e.code == 401 or urlsplit(e.geturl() or "").hostname == self.auth_host:
                    raise self._rejected()
                if (e.code != 429 and e.code < 500) or attempt == self.attempts:
                    raise HumbleBundleError("Could not retrieve '%s': %d %s" %
                                            (path, e.code, e.reason))
                log.info("Retrying '%s': %d %s", path, e.code, e.reason)
                time.sleep(self.retry_seconds * attempt)


    def _find_action(self, path, name):
        '''Id of a server action, from the scripts of a page that uses it'''
        page = self._fetch(path)
        if humblesite.is_login_redirect(page):
            raise self._rejected()
        for script in humblesite.script_paths(page):
            action = humblesite.find_action(self._fetch(script), name)
            if action:
                return action
        raise HumbleBundleError(self._site_changed("no action %s" % name))


    def _call_action(self, path, action, request):
        '''Answer of a server action, as if called by a page of the site'''
        postdata, headers = request
        return self._fetch(path, postdata, dict(headers, **{
            'Accept'     : "text/x-component",
            'Next-Action': action,
            'Origin'     : self.url}))


    def _list_library(self):
        action = self._find_action(humblesite.LIBRARY_PATH, humblesite.LIST_ACTION)
        items = []
        page  = 1
        while True:
            answer = self._call_action(humblesite.LIBRARY_PATH, action,
                                       humblesite.list_request(page, self.list_limit))
            results, total = self._parse(humblesite.parse_list, answer)
            if results is None:
                raise self._rejected()
            items += results
            if not results or len(items) >= total:
                return items
            page += 1


    def _purchase_path(self, purchase):
        return "%s/%s" % (humblesite.LIBRARY_PATH, quote(purchase, safe=""))


    def _read_purchase(self, purchase):
        log.info("Retrieving purchase '%s'", purchase)
        payload = self._fetch(self._purchase_path(purchase),
                              headers={'RSC': "1", 'Accept': "text/x-component"})
        if humblesite.is_login_redirect(payload):
            raise self._rejected()
        return self._parse(humblesite.parse_purchase, payload)


    def _signed_url(self, game, entitlement, filename):
        '''Temporary link to a file. Only some purchase pages have it already'''
        url = humblesite.find_signed_url(entitlement.get('signedUrls'), filename)
        if url:
            return url
        path = self._purchase_path(game['bundle'])
        answer = self._call_action(path,
                                   self._find_action(path, humblesite.SIGN_ACTION),
                                   humblesite.sign_request(game['entitlement']))
        for row in humblesite.parse_rows(answer):
            url = humblesite.find_signed_url(row, filename)
            if url:
                return url
        raise HumbleBundleError("Humble Bundle gave no download link for '%s'" %
                                game['machine_name'])


    def _save_data(self):
        for obj in ['bundles', 'games']:
            path = osp.join(self.configdir, "%s.json" % obj)
            try:
                with open(path, 'w') as f:
                    json.dump(getattr(self, obj), f,
                              indent=2, separators=(',', ': '), sort_keys=True)
                os.chmod(path, 0o600)
            except IOError as e:
                log.error("Error saving cache data: %s", e)


    def download(self, name, path=None, bittorrent=False,
                 dtype=None, arch=None, platform=None, serverfile=None,
                 type_pref=".deb", arch_pref="64"):

        game = self.get_game(name)

        # Files may have been replaced since the last update
        entitlement = None
        if game.get('entitlement'):
            entitlement = self._read_purchase(game['bundle'])[1].get(game['entitlement'])
            if not entitlement:
                raise HumbleBundleError("'%s' has no files. Try --update" % name)
            game['downloads'] = self._parse(humblesite.game_downloads, entitlement)

        d = self._choose_download(name=name, dtype=dtype, arch=arch,
                                  platform=platform, serverfile=serverfile,
                                  type_pref=type_pref, arch_pref=arch_pref)
        if not d:
            return

        # MD5 sum matches direct download files, not .torrent ones.
        if bittorrent:
            md5 = None
        else:
            md5 = d.get('md5', '').lower() or None

        url = d['url'].get('bittorrent' if bittorrent else 'web','')
        if not url:
            log.error("Selected download has no URL")
            return

        if entitlement:
            url = self._signed_url(game, entitlement, url)

        print("Downloading '%s' [%s]\t%s" % (
            game['human_name'], game['machine_name'], self._download_info(d)))
        try:
            return super(HumbleBundle, self).download(url, path, md5)
        except httpbot.HTTPError as e:
            # Handle Unauthorized/Not Found (most likely outdated download URL)
            if not e.code in (403, 404):
                raise
            raise HumbleBundleError(
                "Download error: %d %s" %
                (e.code, e.reason))

    def _download_basename(self, d):
        basename = osp.basename(urlsplit(d.get('url', {}).get('web', "")).path)
        return basename

    def _download_info(self, d):
        a = "\t(%s-bit)" % d['arch'] if d.get('arch', None) else ""
        return "\t\t%-20s%s\t%8s\t%s" % (d['name'], a, d['human_size'],
                                         self._download_basename(d))


    def _choose_download(self, name, dtype=None, arch=None, platform=None,
                         serverfile=None, type_pref=None, arch_pref=None):

        game = self.get_game(name)
        candidates = []
        finalists = []

        # Eliminate the ones that do not match the explicit request
        for plat in game.get('downloads', []):
            if plat.get('platform', '') == platform:
                for download in plat.get('download_struct', []):
                    if download in candidates:
                        continue
                    if not download.get('url', ''):
                        continue
                    if (serverfile and
                        serverfile.lower() !=
                            self._download_basename(download).lower()):
                        continue
                    if (dtype and
                        dtype.lower() not in download.get('name','').lower()):
                        continue
                    if not download.get('arch', ''):
                        if re.search('(?:32|64)[- ]?bit|i386|x86_64',
                                     download.get('name','')):
                            if '64' in download['name']:
                                download['arch'] = "64"
                            else:
                                download['arch'] = "32"
                    if (arch and
                        download.get('arch', '') and
                        download['arch'] != arch):
                        continue

                    candidates.append(download)

        if len(candidates) == 1:
            return candidates[0]

        if len(candidates) == 0:
            log.error("No valid downloads for game '%s' [%s]\n\t criteria %r",
                      game['human_name'], game['machine_name'],
                      {'dtype':dtype,
                       'arch':arch,
                       'serverfile':serverfile,
                       'platform':platform})
            return

        log.debug("Many download candidates for '%s' [%s]\n\tcriteria %r:\n%s",
                  game['human_name'], game['machine_name'],
                  {'dtype':dtype,
                   'arch':arch,
                   'serverfile':serverfile,
                   'platform':platform},
                  json.dumps(candidates, indent=2))

        # Try type (download name) preference
        if not dtype and type_pref:
            for download in candidates:
                if type_pref.lower() in download.get('name', '').lower():
                    finalists.append(download)

        if len(finalists) == 1:
            return finalists[0]

        # Multiple finalists. Set them as next candidates
        # If no finalists, candidates remain the same
        if len(finalists) > 1:
            candidates = finalists[:]
        finalists = []

        # Try arch preference
        if not arch and arch_pref:
            for download in candidates:
                if download.get('arch', '') and download['arch'] == arch_pref:
                    finalists.append(download)

        if len(finalists) == 1:
            return finalists[0]

        # Try type again, with more restrictive matching
        if dtype:
            for rule in ('starts', 'is'):
                if finalists:
                    candidates = finalists[:]
                    finalists = []
                for download in candidates:
                    name = download.get('name', '').lower()
                    if ((rule == 'is'     and name == dtype.lower()) or
                        (rule == 'starts' and name.startswith(dtype.lower()))):
                        finalists.append(download)
                if len(finalists) == 1:
                    return finalists[0]

        # Give up
        log.error("Too many download candidates for '%s' [%s]."
                  " Improve criteria to narrow it down.%s",
                  game['human_name'], game['machine_name'],
                  "".join(["\n%s" % self._download_info(x)
                           for x in finalists or candidates]))
        #log.debug("\n%s", json.dumps(finalists or candidates, indent=2))
        return


    def install(self, name, method=None):
        # References:
        # Steam: https://developer.valvesoftware.com/wiki/Steam_browser_protocol
        # USC:   https://software-center.ubuntu.com/subscriptions/
        # Mojo:  scripts/mojosetup_mainline.lua

        game = self.get_game(name)
        method = method or game.get('install', "").lower()

        def execute(command, cwd=None):
            return executecmd(shlex.split(command), cwd)

        def executecmd(command, cwd=None):
            try:
                log.debug("Executing: %s", command)
                subprocess.check_call(command, cwd=cwd)
            except (subprocess.CalledProcessError, OSError) as e:
                if getattr(e, 'errno', 0) == 2:  # OSError, No such file or directory
                    log.error("Error installing '%s': %s: %s",
                              name, e.strerror, shlex.split(command)[0])
                else:
                    log.error("Error installing '%s': %s", name, e)

        def download(specs):
            for spec in specs:
                specs[spec] = game.get(spec, specs[spec])
            specs['dtype'] = specs.pop('download', None)
            # make sure cachedir ends with a trailing slash, see HttpBot.download()
            return self.download(name, path=osp.join(self.cachedir, ''), **specs)

        if not method:
            raise HumbleBundleError("No install data for '%s', please check '%s'"
                                    " or use --method" %
                                    (name, self.gamedata))

        elif method == "deb":
            specs = dict(download=None, arch=None, platform="linux",
                         type_pref=".deb", arch_pref="64")
            deb = download(specs)
            if deb:
                execute("sudo dpkg --force-depends --install '%s'" % deb)
                execute("sudo apt-get --yes --fix-broken install")

        elif method == "apt":
            package = game.get("package", name)
            execute('sudo apt-get install --yes "%s"' % package)

        elif method == "steam":
            try:
                execute("steam steam://install/%d" % game['steamid'])
            except KeyError:
                raise HumbleBundleError(
                    "No steamid for steam-installable game '%s'" % name)

        elif method == "mojo":
            specs = dict(download=None, arch=None, platform="linux",
                         type_pref="sh", arch_pref="64")
            installer = download(specs)
            if not installer:
                raise HumbleBundleError(
                    "Could not download installer for game '%s'" % name)

            path = osp.join(osp.expanduser("~/.local/opt"),
                            game.get('mojoname', name.split("_", 1)[0].title()))
            execute("chmod +x '%s'" % installer)
            execute("'%s' -- --destination '%s' --noreadme --noprompt"
                    " --nooptions --i-agree-to-all-licenses" %
                    (installer, path))

        elif method == "air":
            specs = dict(download=None, arch=None, platform="linux",
                         type_pref="air", arch_pref="64")
            installer = download(specs)
            if not installer:
                raise HumbleBundleError(
                    "Could not download installer for game '%s'" % name)

            adobeair = "/usr/bin/Adobe AIR Application Installer"
            if not osp.isfile(adobeair):
                self.install('adobeair')
            execute("'%s' '%s'" % (adobeair, installer))

        elif method == "custom":
            specs = dict(download=None, arch=None, platform="linux",
                         type_pref=None, arch_pref="64")
            archive = download(specs)
            if not archive:
                raise HumbleBundleError(
                    "Could not download installer for game '%s'" % name)

            hookdir = osp.join(self.datadir, "hooks", name)
            hookfile = osp.join(hookdir, "%s.install.hook" % name)
            basename = game.get('basename', name.split("_", 1)[0])
            # FIXME: Make sure basename is valid: single word, no punc, etc
            installdir = osp.join(osp.expanduser("~"), '.local', 'opt',
                                  game.get('dirname', basename))
            executecmd([hookfile,
                        basename,
                        installdir,
                        osp.abspath(archive),
                        name,
                        game.get('human_name', ''),
                        game.get('icon', '')],
                       cwd=hookdir)

        else:
            log.error("Invalid install method for '%s': '%s'", name, method)


    def uninstall(self, name, method=None):
        game = self.get_game(name)
        method = method or game.get('install', "").lower()
        command = ""
        installdir = ""
        popenargs = {}

        if not method:
            raise HumbleBundleError("No install data for '%s',"
                                    " please check '%s'" %
                                    (name, self.gamedata))

        elif method in ["deb", "apt", "air"]:
            package = game.get("package", name)
            command = 'sudo apt-get remove --auto-remove --yes "%s"' % package

        elif method == "steam":
            try:
                command = "steam steam://uninstall/%d" % game['steamid']
            except KeyError:
                raise HumbleBundleError(
                    "No steamid for steam-installable game '%s'" % name)

        elif method == "mojo":
            mojoname = game.get('mojoname', name.split("_", 1)[0].title())
            installdir = osp.join(osp.expanduser("~"), '.local', 'opt', mojoname)
            uninstaller = osp.join(installdir, "uninstall-%s.sh" % mojoname)
            command = "'%s' --noprompt" % uninstaller
            # "Disable" install dir removal as user can cancel uninstall in GUI
            installdir = ""

        elif method == "custom":
            basename = game.get('basename', name.split("_", 1)[0])
            uninstaller = osp.join(osp.expanduser("~"), '.local', 'opt',
                                  game.get('dirname', basename), "uninstall")
            if not osp.isfile(uninstaller):
                hookdir = osp.join(self.datadir, "hooks", name)
                uninstaller = osp.join(hookdir, "%s.uninstall.hook" % name)
                popenargs['cwd'] = hookdir
            command = "'%s'" % uninstaller

        else:
            log.error("Invalid uninstall method for '%s': '%s'", name, method)

        if not command:
            return

        try:
            log.debug("Executing: %s", command)
            subprocess.check_call(shlex.split(command), **popenargs)
            if installdir:
                log.debug("Removing '%s'", installdir)
                shutil.rmtree(installdir, ignore_errors=True)
        except (subprocess.CalledProcessError, OSError) as e:
            if getattr(e, 'errno', 0) == 2:  # OSError, No such file or directory
                log.error("Error uninstalling '%s': %s: %s",
                          name, e.strerror, shlex.split(command)[0])
            else:
                log.error("Error uninstalling '%s': %s", name, e)


    def get_game(self, name):
        # Get game, if exists
        log.info("Retrieving game info for '%s'", name)
        try:
            return self.games[name]
        except KeyError:
            raise HumbleBundleError("Game not found: %s" % name)


    def get_bundle(self, name):
        # Get bundle, if exists
        log.info("Retrieving bundle info for '%s'", name)
        try:
            return self.bundles[name]
        except KeyError:
            raise HumbleBundleError("Bundle not found: %s" % name)



def main(argv=None):
    if argv == None:
        argv = sys.argv[1:]
    args, parser = parseargs(argv)
    logging.basicConfig(level=getattr(logging, args.loglevel.upper(), None),
                        format='%(asctime)s\t%(levelname)-8s\t%(message)s')

    if args.clear:
        clear_auth()
        return

    hb = HumbleBundle(read_session(args), debug=args.debug, update=args.update)

    if args.list is not None:
        games = hb.games
        if isinstance(args.list, str):
            games = {k: v for k, v in hb.games.items() if re.search(args.list, k)}

        if args.platform is not None:
            hasPlatform = lambda v, p: any(__ for __ in v['downloads'] if __['platform'] == p)
            games = {k: v for k, v in games.items() if hasPlatform(v, args.platform)}

        for key in sorted(games.keys()):
            print("%s" % (hb.games[key]['human_name'] if args.human else key))

    elif args.show:
        def print_key(key, alias=None, obj=None):
            print("%-10s: %s" % (alias or key,
                                 getattr(obj or game, 'get')(key.lower(), '')))

        game = hb.get_game(args.show)
        if args.json:
            print(json.dumps(game, indent=2, separators=(',', ': '),
                             sort_keys=True))
            return
        print_key('machine_name', 'Game')
        print_key('human_name', 'Name')
        print_key('', 'Bundles')
        for bundle in hb.bundles.values():
            if game.get('machine_name', '') in bundle.get('games', []):
                print("\t%s [%s]" % (bundle['human_name'],
                                     bundle['machine_name']))
        print_key('', 'Downloads')
        platform_prev = None
        for download in sorted(game.get('downloads', []),
                               key=lambda k: k['platform']):
            platform = download.get('platform', '')
            if platform_prev != platform:
                print("\t%s" % platform)
                platform_prev = platform
            for d in download.get('download_struct', []):
                if 'url' not in d:
                    continue
                print(hb._download_info(d))

    elif args.show_bundle:
        def print_key(key, alias=None, obj=None):
            print("%-10s: %s" % (alias or key,
                                 getattr(obj or bundle, 'get')(key.lower(), '')))

        bundle = hb.get_bundle(args.show_bundle)
        if args.json:
            print(json.dumps(bundle, indent=2, separators=(',', ': '),
                             sort_keys=True))
            return
        print_key('machine_name', 'Bundle')
        print_key('human_name', 'Name')
        print_key('', 'Games')
        for name in sorted(bundle['games']):
            game = hb.get_game(name)
            print("\t%s\t[%s]" % (game['human_name'], game['machine_name']))

    elif args.list_bundles:
        for bundle in sorted(hb.bundles.items()):
            if args.human:
                print(bundle[1]['human_name'])
            else:
                print("%s\t%s" % (bundle[1]['machine_name'],
                                  bundle[1]['human_name']))

    elif args.download:
        if not hb.download(name=args.download,
                           path=args.path,
                           dtype=args.type,
                           arch=args.arch,
                           bittorrent=args.bittorrent,
                           platform=args.platform,
                           serverfile=args.serverfile):
            return 1

    elif args.install:
        hb.install(args.install, args.method)

    elif args.uninstall:
        hb.uninstall(args.uninstall, args.method)

    else:
        if not args.update:
            parser.print_usage()


def clear_auth(cookiejar=None):
    '''Delete the saved session'''
    cookiejar = cookiejar or COOKIEJAR
    try:
        log.debug("Deleting '%s'", cookiejar)
        os.remove(cookiejar)
    except OSError as e:
        log.debug(e)
    log.info("Finished clearing authentication")


def read_session(args):
    '''Session cookie given in the command line, as (name, value). None if not given'''
    if args.auth:
        session = humblesite.parse_session(args.auth)
        source = "--auth"
    elif args.cookies:
        source = "'%s'" % args.cookies
        try:
            with open(args.cookies) as fd:
                session = humblesite.find_session(json.load(fd))
        except (IOError, ValueError) as e:
            raise HumbleBundleError("Could not read cookies from %s: %s" % (source, e))
    else:
        return None
    if not session:
        raise HumbleBundleError("No %s... cookie in %s" %
                                (humblesite.SESSION_COOKIE_PREFIX, source))
    return session


def parseargs(argv=None):
    parser = argparse.ArgumentParser(
        description="Humble Bundle Manager",)

    parser.add_argument('-v', '--verbose', dest='loglevel',
                        action="store_const",
                        const="info", default="warn",
                        help="Output informative messages")
    parser.add_argument('-D', '--debug', dest='loglevel',
                        action="store_const", const="debug",
                        help="Output debug information")
    parser.add_argument('-Q', '--quiet', dest='loglevel',
                        action="store_const", const="critical",
                        help="Output only necessary information")
    parser.add_argument('-u', '--update', dest='update',
                        default=False, action="store_true",
                        help="Fetch all games and bundles data from the server,"
                            " rebuilding the cache")

    group = parser.add_argument_group("Authentication Options")
    group.add_argument('-A', '--auth', dest='auth', metavar="NAME=VALUE",
                        help="Session cookie, whose name starts with %s" %
                            humblesite.SESSION_COOKIE_PREFIX)
    group.add_argument('-c', '--cookies', dest='cookies', metavar="FILE",
                       help="JSON file with a list of browser cookies,"
                            " to read the session cookie from")
    group.add_argument('-C', '--clear',
                       default=False, action="store_true",
                       help="Delete the saved session")

    group = parser.add_argument_group("Commands")
    group.add_argument('-l', '--list', dest='list',
                        const=True, nargs='?', metavar="REGEX",
                        help="List all available Games (Products),"
                            " including Soundtracks and eBooks,"
                            " optionally filtered by REGEX. If --platform is given,"
                            " filter by platform also.")
    group.add_argument('-L', '--list-bundles', dest='list_bundles',
                        default=False, action="store_true",
                        help="List all available Bundles (Purchases), "
                            "including Store Front (single product) purchases")
    group.add_argument('-s', '--show', dest='show', metavar="GAME",
                        help="Show all info about selected game")
    group.add_argument('-S', '--show-bundle', dest='show_bundle',
                        metavar="BUNDLE",
                        help="Show all info about selected bundle")
    group.add_argument('-d', '--download', dest='download', metavar="GAME",
                        help="Download the selected game")
    group.add_argument('-i', '--install', dest='install', metavar="GAME",
                        help="Install selected game")
    group.add_argument('-I', '--uninstall', dest='uninstall', metavar="GAME",
                        help="Uninstall selected game")

    group = parser.add_argument_group("List Options")
    group.add_argument('-H', '--human', dest='human',
                        default=False, action="store_true",
                        help="Output human-friendly game names in --list/--list-bundles")

    group = parser.add_argument_group("Show Options")
    group.add_argument('-j', '--json', dest='json',
                        default=False, action="store_true",
                        help="Output --show/--show-bundle in machine-readable,"
                            " JSON format")

    group = parser.add_argument_group("Download Options")
    group.add_argument('-t', '--type', dest='type', metavar="NAME",
                        help="Type (name) of the download,"
                            " for example '.deb', 'mojo', 'flash', etc")
    group.add_argument('-a', '--arch', dest='arch', choices=['32', '64'],
                        help="Download architecture: 32-bit (also known as i386)"
                            " or 64-bit (amd64, x86_64, etc)")
    default = "linux"
    group.add_argument('-p', '--platform', dest='platform',
                        default=default,
                        choices=['windows', 'mac', 'linux', 'android', 'audio',
                                 'ebook', 'comedy', 'video'],
                        help="Download platform. Default is '%s'" % default)
    group.add_argument('-F', '--server-file', dest='serverfile', metavar="FILE",
                        help="Basename of the server file to download."
                            " Useful when no combination of --type, --arch"
                            " and --platform is enough to narrow down choices"
                            " to a single download.")
    group.add_argument('-b', '--bittorrent', dest='bittorrent',
                        default=False, action="store_true",
                        help="Download bittorrent file instead of direct download")
    group.add_argument('-f', '--path', dest='path',
                        help="Path to download. If PATH is a directory,"
                            " default download basename will be used."
                            " If omitted, download to current directory.")

    group = parser.add_argument_group("Install Options")
    group.add_argument('-m', '--method', dest='method',
                        choices=['custom', 'deb', 'apt', 'mojo', 'air', 'steam'],
                        help="Use this method instead of the default"
                            " for (un-)installing a game")

    args = parser.parse_args(argv)
    args.debug = args.loglevel=='debug'
    return args, parser


def cli():
    global APPNAME, CONFIGDIR, CACHEDIR, COOKIEJAR

    APPNAME   = osp.basename(osp.splitext(__file__)[0])
    CONFIGDIR = xdg.save_config_path(APPNAME)  # creates the dir
    CACHEDIR  = osp.join(xdg.xdg_cache_home, APPNAME)
    COOKIEJAR = osp.join(CONFIGDIR, "cookies.txt")
    # No changes in DATADIR

    try:
        sys.exit(main())

    except KeyboardInterrupt:
        pass
    except HumbleBundleError as e:
        log.critical(e)
        sys.exit(1)
    except Exception as e:
        log.critical(e, exc_info=True)
        sys.exit(1)


if __name__ == '__main__':
    cli()
