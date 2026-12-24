# -*- coding: utf-8 -*-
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
#
# Reads what humblebundle.com sends. The site is a Next.js app without a public
# API: its pages and server actions answer with React "flight" payloads, made of
# rows such as '1b:{"json": ...}'. Nothing here touches the network.

import json
import re

# The session cookie's name is this plus a suffix chosen by Humble
SESSION_COOKIE_PREFIX = "ory_session_"

LIBRARY_PATH = "/home/library"
LIST_ACTION = "filterUserLibrary"
SIGN_ACTION = "getSignedUrlsForEntitlements"

# The only library item type that has files; the others are third-party keys
DOWNLOAD_TYPE = "download_drm_free"

MULTIPART_BOUNDARY = "----humblebundlemanagerform"

SCRIPT_PATH = re.compile(r'/_next/static/chunks/[^"\'\\\s<>]+?\.js')


class SiteChangedError(ValueError):
    """The answer does not have the expected shape"""


def parse_session(text):
    """Return (name, value) of the session cookie in a 'name=value' string,
        which may be a whole Cookie header. None if there is no such cookie
    """
    for pair in text.split(";"):
        name, _, value = pair.strip().partition("=")
        if is_session_name(name) and value:
            return name, value
    return None


def find_session(cookies):
    """Return (name, value) of the session cookie in a list of browser cookies,
        each a dict with at least 'name' and 'value'. None if there is no such cookie
    """
    if not isinstance(cookies, list):
        return None
    for cookie in cookies:
        if (isinstance(cookie, dict) and cookie.get("value") and
            is_session_name(cookie.get("name"))):
            return cookie["name"], cookie["value"]
    return None


def is_session_name(name):
    return (isinstance(name, str) and name.startswith(SESSION_COOKIE_PREFIX) and
            len(name) > len(SESSION_COOKIE_PREFIX))


def is_login_redirect(payload):
    """Without a valid session, pages still answer 200 but redirect to the login"""
    return b"NEXT_REDIRECT" in payload and b"/self-service/login" in payload


def script_paths(page):
    """Paths of the scripts named by a page, without repetitions"""
    return list(dict.fromkeys(SCRIPT_PATH.findall(page.decode("utf-8", "replace"))))


def find_action(script, name):
    """Id of a server action in a script. It changes when Humble deploys"""
    match = re.search(r'createServerReference\)?\(\s*"([0-9a-f]+)"[^"]*"%s"' % re.escape(name),
                      script.decode("utf-8", "replace"))
    return match.group(1) if match else None


def clean(value):
    """Replace the flight markers for undefined values and escaped dollar signs"""
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if value == "$undefined":
        return None
    if isinstance(value, str) and value.startswith("$$"):
        return value[1:]
    return value


def parse_rows(payload):
    """Yield the JSON value of each row of a flight payload"""
    pos = 0
    while pos < len(payload):
        colon = payload.find(b":", pos)
        if colon < 0:
            return
        start = colon + 1

        # Text rows are sized in bytes and do not end in a newline
        text = re.compile(br"T([0-9a-f]+),").match(payload, start)
        if text:
            pos = text.end() + int(text.group(1), 16)
            continue

        end = payload.find(b"\n", start)
        if end < 0:
            end = len(payload)
        pos = end + 1
        try:
            yield clean(json.loads(payload[start:end].decode("utf-8")))
        except ValueError:
            continue  # Module imports, hints and errors


def find_key(value, key):
    """First value stored under key, at any depth. None if there is none"""
    if isinstance(value, dict):
        if value.get(key) is not None:
            return value[key]
        value = list(value.values())
    if isinstance(value, list):
        for child in value:
            found = find_key(child, key)
            if found is not None:
                return found
    return None


def list_request(page, limit):
    """Body and headers that ask the list action for a page of the library"""
    fields = [("_1_" + name, value) for name, value in (
        ("requestId", "1"),
        ("query", ""),
        ("sort", "mostRecent"),
        ("cursor", str((page - 1) * limit)),
        ("page", str(page)),
        ("limit", str(limit)),
        ("hideRevealed", "false"),
        ("hideExpired", "false"),
        ("dateExpires", ""),
    )]
    # Must be last: otherwise the fields above are ignored without an error
    fields.append(("0", '[null,"$K1"]'))

    lines = []
    for name, value in fields:
        lines += ["--" + MULTIPART_BOUNDARY,
                  'Content-Disposition: form-data; name="%s"' % name,
                  "",
                  value]
    lines += ["--" + MULTIPART_BOUNDARY + "--", ""]
    return ("\r\n".join(lines).encode("utf-8"),
            {"Content-Type": "multipart/form-data; boundary=" + MULTIPART_BOUNDARY})


def sign_request(entitlement):
    """Body and headers that ask the sign action for the links of a game"""
    return (json.dumps([[entitlement]]).encode("utf-8"),
            {"Content-Type": "text/plain;charset=UTF-8"})


def parse_list(payload):
    """Return (items, total) of a list action's answer. Items is None if the
        session was rejected
    """
    for row in parse_rows(payload):
        if not isinstance(row, dict) or not ("results" in row or "error" in row):
            continue
        if row.get("error") == "not_authenticated":
            return None, 0
        total = (row.get("pagination") or {}).get("totalDocs")
        if not row.get("success") or not isinstance(row.get("results"), list) or not isinstance(total, int):
            raise SiteChangedError("the library list failed: %s" % row.get("error"))
        return row["results"], total
    raise SiteChangedError("the library list has no results")


def parse_purchase(payload):
    """Return (title, entitlements) of a purchase page, entitlements being a
        dict of the DRM-free items that have files, by id
    """
    item = None
    for row in parse_rows(payload):
        item = find_key(row, "userLibraryItem")
        if item is not None:
            break
    if not isinstance(item, dict) or not isinstance(item.get("entitlements"), dict):
        raise SiteChangedError("the purchase page has no library item")

    entitlements = {}
    for entitlement in as_list(item["entitlements"].get("downloads"), "downloads"):
        if entitlement.get("type") == DOWNLOAD_TYPE and entitlement.get("downloads"):
            entitlements[entitlement["id"]] = entitlement
    return item.get("title") or "", entitlements


def as_list(value, name):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise SiteChangedError("the purchase page has unreadable %s" % name)
    return value


def game_downloads(entitlement):
    """The 'downloads' of a game, in the format of Humble's former API"""
    downloads = []
    for platform in as_list(entitlement.get("downloads"), "platforms"):
        structs = []
        for info in as_list(platform.get("downloadStruct"), "files"):
            struct = {
                "name": info.get("name") or "",
                "human_size": info.get("size") or human_size(info.get("fileSize")),
                "url": {k: v for k, v in (info.get("url") or {}).items() if v},
            }
            for key, source in (("arch", "arch"), ("file_size", "fileSize"),
                                ("md5", "md5"), ("sha1", "sha1"),
                                ("timestamp", "timestamp")):
                if info.get(source) is not None:
                    struct[key] = info[source]
            structs.append(struct)
        downloads.append({
            "machine_name": platform.get("key") or "",
            "platform": platform.get("platform") or "",
            "download_struct": structs,
        })
    return downloads


def human_size(size):
    if not isinstance(size, (int, float)):
        return ""
    for unit in ("bytes", "KB", "MB"):
        if size < 1024:
            break
        size /= 1024.0
    else:
        unit = "GB"
    return "%.*f %s" % (0 if unit == "bytes" else 1, size, unit)


def find_signed_url(value, filename):
    """Signed link to a file in decoded links, which nest differently in pages
        and in the sign action's answer. None if there is none
    """
    if isinstance(value, dict):
        url = value.get(filename)
        if isinstance(url, str) and url.startswith("https://"):
            return url
        value = list(value.values())
    if isinstance(value, list):
        for child in value:
            url = find_signed_url(child, filename)
            if url:
                return url
    return None
