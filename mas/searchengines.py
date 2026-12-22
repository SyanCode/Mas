"""Google Search Console and Bing Webmaster Tools: prove a site is ours, send its sitemap, read what the engine
knows (indexed or not, searches, clicks, position). And IndexNow, which tells Bing and others about changed pages.

Google: a service account (a JSON key made once in Google Cloud), so nothing expires and no browser is needed.
Bing: the API key of the person's account. Both keys are kept encrypted (mas.seoengine) and never put in an error
message: Bing takes its key in the address, so addresses are never repeated in errors either.

Neither engine lets a program ask for an ordinary page to be indexed *now* in Google: its Indexing API is for job
offers and live videos only. The sitemap and the "Request indexing" button of Search Console are the honest ways."""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

# (method, url, headers, body) -> (status, parsed JSON or None)
Opener = Callable[[str, str, dict, bytes | None], tuple[int, Any]]

TOKEN_URL = "https://oauth2.googleapis.com/token"  # never the token_uri of the file someone pasted
SEARCH = "https://www.googleapis.com/webmasters/v3"
INSPECT = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
VERIFY = "https://www.googleapis.com/siteVerification/v1"
SCOPES = "https://www.googleapis.com/auth/webmasters https://www.googleapis.com/auth/siteverification"
BING = "https://ssl.bing.com/webmaster/api.svc/json"
BING_CNAME = "verify.bing.com"
INDEXNOW = "https://api.indexnow.org/indexnow"
EMAIL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*@[a-z0-9.-]+\.gserviceaccount\.com$")
BING_KEY_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
MAX_BODY = 8 * 1024 * 1024


class SearchError(Exception):
    """``status``: the HTTP answer of the engine (503 when it was not reached, 0: refused before asking)."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # the key travels in the address or a header: it goes to the engine itself, nowhere else


_open = urllib.request.build_opener(_NoRedirect).open


def urllib_opener(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _open(req, timeout=30) as resp:
            raw, status = resp.read(MAX_BODY), resp.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(MAX_BODY), exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SearchError(f"cannot reach {urlsplit(url).hostname}: {type(exc).__name__}", 503) from None
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# -- Google ------------------------------------------------------------------------------------------


def read_service_account(text: str) -> dict:
    """The two fields Mas needs from the JSON key file, checked."""
    try:
        data = json.loads(text)
    except ValueError:
        raise SearchError("this is not a JSON file: paste the whole key file of the service account") from None
    if not isinstance(data, dict) or data.get("type") != "service_account":
        raise SearchError("this is not the key of a service account (\"type\": \"service_account\")")
    email, pem = str(data.get("client_email", "")), str(data.get("private_key", ""))
    if not EMAIL_RE.fullmatch(email):
        raise SearchError("the file has no valid client_email")
    _load_key(pem)
    return {"client_email": email, "private_key": pem, "project": str(data.get("project_id", ""))[:100]}


def _load_key(pem: str) -> rsa.RSAPrivateKey:
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise SearchError("the private key of the file cannot be read") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise SearchError("the private key of the file is not an RSA key")
    return key


class Google:
    def __init__(self, creds: dict, opener: Opener | None = None) -> None:
        self.creds = creds
        self.opener = opener or urllib_opener
        self._token = ("", 0.0)

    def _bearer(self) -> str:
        token, until = self._token
        now = time.time()
        if token and now < until:
            return token
        claims = {"iss": self.creds["client_email"], "scope": SCOPES, "aud": TOKEN_URL, "iat": int(now), "exp": int(now) + 3600}
        head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "." + _b64(json.dumps(claims).encode())
        sign = _load_key(self.creds["private_key"]).sign(head.encode(), padding.PKCS1v15(), hashes.SHA256())
        body = urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": f"{head}.{_b64(sign)}"}).encode()
        status, data = self.opener("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body)
        if status != 200 or not isinstance(data, dict) or not data.get("access_token"):
            why = data.get("error_description") or data.get("error") if isinstance(data, dict) else ""
            raise SearchError(f"Google refused the key: {str(why or f'HTTP {status}')[:200]}", status)
        self._token = (data["access_token"], now + min(int(data.get("expires_in", 3600)), 3600) - 120)
        return self._token[0]

    def call(self, method: str, url: str, body: dict | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self._bearer()}", "Accept": "application/json"}
        raw = None
        if body is not None:
            raw, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        elif method in ("PUT", "POST"):
            raw = b""
        status, data = self.opener(method, url, headers, raw)
        if status >= 300:
            err = data.get("error") if isinstance(data, dict) else None
            why = err.get("message") if isinstance(err, dict) else err
            raise SearchError(f"Google: {str(why or f'HTTP {status}')[:400]}", status)
        return data if isinstance(data, dict) else {}

    def sites(self) -> dict[str, str]:
        """``{property: permission}`` of what this account sees, proven or not."""
        return {s["siteUrl"]: s.get("permissionLevel", "") for s in self.call("GET", f"{SEARCH}/sites").get("siteEntry", [])
                if isinstance(s, dict) and s.get("siteUrl")}

    def add_site(self, prop: str) -> None:
        self.call("PUT", f"{SEARCH}/sites/{quote(prop, safe='')}")

    def dns_token(self, zone: str) -> str:
        """The TXT value that proves ``zone`` is ours."""
        data = self.call("POST", f"{VERIFY}/token", {"site": {"type": "INET_DOMAIN", "identifier": zone},
                                                       "verificationMethod": "DNS_TXT"})
        token = str(data.get("token", ""))
        if not re.fullmatch(r"google-site-verification=[A-Za-z0-9_-]{10,200}", token):
            raise SearchError("Google gave no usable verification record")
        return token

    def verify_dns(self, zone: str, owners: list[str]) -> None:
        """Ask Google to look at the TXT record; ``owners`` also become owners (the person's own Google account)."""
        body: dict = {"site": {"type": "INET_DOMAIN", "identifier": zone}}
        if owners:
            body["owners"] = [self.creds["client_email"], *owners]
        self.call("POST", f"{VERIFY}/webResource?verificationMethod=DNS_TXT", body)

    def submit_sitemap(self, prop: str, url: str) -> None:
        self.call("PUT", f"{SEARCH}/sites/{quote(prop, safe='')}/sitemaps/{quote(url, safe='')}")

    def sitemaps(self, prop: str) -> list[dict]:
        rows = self.call("GET", f"{SEARCH}/sites/{quote(prop, safe='')}/sitemaps").get("sitemap", [])
        return [{"url": str(r.get("path", "")), "submitted": r.get("lastSubmitted"), "read": r.get("lastDownloaded"),
                 "pending": bool(r.get("isPending")), "errors": _int(r.get("errors")), "warnings": _int(r.get("warnings"))}
                for r in rows if isinstance(r, dict)]

    def analytics(self, prop: str, start: str, end: str, host: str, dimensions: list[str], limit: int = 500) -> list[dict]:
        """Clicks, impressions, position; ``host`` keeps one site of a whole-domain property."""
        body: dict = {"startDate": start, "endDate": end, "dimensions": dimensions, "rowLimit": limit, "type": "web"}
        if prop.startswith("sc-domain:"):
            body["dimensionFilterGroups"] = [{"filters": [{"dimension": "page", "operator": "includingRegex",
                                                            "expression": f"^https?://{re.escape(host)}/"}]}]
        rows = self.call("POST", f"{SEARCH}/sites/{quote(prop, safe='')}/searchAnalytics/query", body).get("rows", [])
        return [{"keys": [str(k)[:300] for k in r.get("keys", [])], "clicks": int(r.get("clicks", 0)), "impressions": int(r.get("impressions", 0)),
                 "ctr": round(float(r.get("ctr", 0)), 4), "position": round(float(r.get("position", 0)), 1)} for r in rows if isinstance(r, dict)]

    def inspect(self, prop: str, url: str) -> dict:
        """Is this page in Google's index, and if not, why (in Google's words)?"""
        res = self.call("POST", INSPECT, {"inspectionUrl": url, "siteUrl": prop}).get("inspectionResult") or {}
        st = res.get("indexStatusResult") or {}
        link = str(res.get("inspectionResultLink") or "")
        return {"url": url, "indexed": st.get("verdict") == "PASS", "coverage": str(st.get("coverageState") or "")[:200],
                "fetch": str(st.get("pageFetchState") or "")[:60], "robots": str(st.get("robotsTxtState") or "")[:60],
                "crawled": st.get("lastCrawlTime"), "canonical": str(st.get("googleCanonical") or "")[:500],
                "link": link if link.startswith("https://search.google.com/") else ""}


def _int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# -- Bing --------------------------------------------------------------------------------------------


def _date(value: object) -> float | None:
    """``/Date(1316156400000-0700)/`` → seconds. The number already is UTC."""
    m = re.match(r"/Date\((-?\d+)", str(value or ""))
    at = int(m.group(1)) / 1000 if m else 0
    return at if at > 0 else None  # the year 1 stands for "never"


class Bing:
    def __init__(self, key: str, opener: Opener | None = None) -> None:
        if not BING_KEY_RE.fullmatch(key):
            raise SearchError("this does not look like a Bing Webmaster API key")
        self.key = key
        self.opener = opener or urllib_opener

    def call(self, name: str, query: dict | None = None, body: dict | None = None) -> Any:
        url = f"{BING}/{name}?{urlencode({**(query or {}), 'apikey': self.key})}"
        headers = {"Accept": "application/json"}
        raw = None
        if body is not None:
            raw, headers["Content-Type"] = json.dumps(body).encode(), "application/json; charset=utf-8"
        status, data = self.opener("POST" if body is not None else "GET", url, headers, raw)
        code = data.get("ErrorCode") if isinstance(data, dict) else None
        if status >= 300 or code:
            why = str(data.get("Message") or "") if isinstance(data, dict) else ""
            raise SearchError(f"Bing: {(why or f'HTTP {status}').replace(self.key, '***')[:300]}", status)
        return data.get("d") if isinstance(data, dict) else None

    def sites(self) -> list[dict]:
        return [{"url": str(s.get("Url", "")), "verified": bool(s.get("IsVerified")),
                 "auth_code": str(s.get("AuthenticationCode") or ""), "dns_code": str(s.get("DnsVerificationCode") or "")}
                for s in self.call("GetUserSites") or [] if isinstance(s, dict)]

    def add_site(self, url: str) -> None:
        self.call("AddSite", body={"siteUrl": url})

    def verify(self, url: str) -> bool:
        return bool(self.call("VerifySite", body={"siteUrl": url}))

    def submit_sitemap(self, site: str, url: str) -> None:
        self.call("SubmitFeed", body={"siteUrl": site, "feedUrl": url})

    def submit_urls(self, site: str, urls: list[str]) -> int:
        """New or changed pages, within the quota of the day."""
        quota = self.call("GetUrlSubmissionQuota", {"siteUrl": site}) or {}
        urls = urls[:max(0, min(_int(quota.get("DailyQuota")), _int(quota.get("MonthlyQuota")), 500))]
        if urls:
            self.call("SubmitUrlBatch", body={"siteUrl": site, "urlList": urls})
        return len(urls)

    def sitemaps(self, site: str) -> list[dict]:
        return [{"url": str(f.get("Url", "")), "status": str(f.get("Status") or "")[:60], "urls": _int(f.get("UrlCount")),
                 "submitted": _date(f.get("Submitted")), "read": _date(f.get("LastCrawled"))}
                for f in self.call("GetFeeds", {"siteUrl": site}) or [] if isinstance(f, dict)]

    def queries(self, site: str) -> list[dict]:
        """One row per search and week: when, clicks, impressions, average position."""
        return [{"query": str(r.get("Query") or "")[:300], "at": _date(r.get("Date")), "clicks": _int(r.get("Clicks")),
                 "impressions": _int(r.get("Impressions")), "position": float(r.get("AvgImpressionPosition") or 0)}
                for r in self.call("GetQueryStats", {"siteUrl": site}) or [] if isinstance(r, dict)]

    def in_index(self, site: str) -> dict:
        """Bing counts the pages of the site it holds, day by day (it has no verdict per page)."""
        rows = [(_date(r.get("Date")) or 0, r) for r in self.call("GetCrawlStats", {"siteUrl": site}) or [] if isinstance(r, dict)]
        if not rows:
            return {}
        at, last = max(rows, key=lambda x: x[0])
        return {"at": at, "pages": _int(last.get("InIndex")), "links": _int(last.get("InLinks")),
                "errors": _int(last.get("Code4xx")) + _int(last.get("Code5xx")), "blocked": _int(last.get("BlockedByRobotsTxt"))}


# -- IndexNow ----------------------------------------------------------------------------------------


def indexnow(host: str, key: str, urls: list[str], opener: Opener | None = None) -> None:
    """Changed pages, announced to Bing, Yandex, Seznam, Naver… (Google does not take part)."""
    body = {"host": host, "key": key, "keyLocation": f"https://{host}/{key}.txt", "urlList": urls[:1000]}
    status, _ = (opener or urllib_opener)("POST", INDEXNOW, {"Content-Type": "application/json; charset=utf-8"}, json.dumps(body).encode())
    if status not in (200, 202):
        raise SearchError(f"IndexNow: HTTP {status}", status)
