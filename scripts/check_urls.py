#!/usr/bin/env python3
"""Check URLs in (untrusted) Community Extension descriptors for known-malicious or suspicious links.

Scans the added lines of a diff (default: `git diff <base>...HEAD` restricted to the community
extensions/ directory) or, with --all-files, the full current contents of those paths.

Checks:
* abuse.ch URLhaus: exact URL and host matches against a bulk list. abuse.ch retired its keyless
  exports (https://urlhaus.abuse.ch/downloads/...) on 21 October 2026, so without a key the script
  uses the URLhaus-derived "online" blocklist published by the malware-filter project (rebuilt from
  URLhaus every 12 hours; https://gitlab.com/malware-filter/urlhaus-filter). If URLHAUS_AUTH_KEY
  is set, the official URLhaus query API is used in addition (exact URL and host lookups).
* URL shorteners, raw IP hosts, non-default ports, userinfo in URLs, punycode / IDN hosts.
* Links to binaries, installers, scripts and archives (skipped for allowlisted hosts, except over
  plain http://, which is always an error).

Uses the Python standard library only.

Exit status: 1 if any error-level finding, 2 if --require-urlhaus is given and no URLhaus data could
be loaded (and there were no errors), 0 otherwise.
"""

import argparse
import dataclasses
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCAN_PATHS = ["extensions"]

URLHAUS_MIRRORS = [
    "https://malware-filter.gitlab.io/malware-filter/urlhaus-filter-online.txt",
    "https://curbengh.github.io/urlhaus-filter/urlhaus-filter-online.txt",
]
URLHAUS_API = "https://urlhaus-api.abuse.ch/v1"
URLHAUS_API_MAX_LOOKUPS = 300
USER_AGENT = "duckdb-community-extensions-url-check/1.0"

SHORTENERS = {
    "1url.com",
    "adf.ly",
    "aka.ms",
    "amzn.to",
    "bit.do",
    "bit.ly",
    "bitly.com",
    "bl.ink",
    "buff.ly",
    "chilp.it",
    "clck.ru",
    "cli.gs",
    "cutt.ly",
    "db.tt",
    "dlvr.it",
    "fb.me",
    "goo.gl",
    "gg.gg",
    "git.io",
    "is.gd",
    "j.mp",
    "lnkd.in",
    "mcaf.ee",
    "ow.ly",
    "po.st",
    "qr.ae",
    "rb.gy",
    "rebrand.ly",
    "s.id",
    "shorte.st",
    "shorturl.at",
    "snip.ly",
    "t.co",
    "t.ly",
    "t.me",
    "tiny.cc",
    "tiny.one",
    "tinyurl.com",
    "trib.al",
    "u.to",
    "urlz.fr",
    "v.gd",
    "x.co",
    "y2u.be",
    "youtu.be",
    "zpr.io",
}
# Shorteners that are commonly used for legitimate, non-obfuscating purposes: warning only.
SOFT_SHORTENERS = {"aka.ms", "youtu.be", "t.me"}

# Hosts (and their subdomains) whose downloads we trust; they skip the binary/download check only.
# Do NOT add hosts that serve arbitrary user content under arbitrary subdomains (e.g. github.io,
# pages.dev, netlify.app, vercel.app, s3.amazonaws.com).
TRUSTED_DOWNLOAD_HOSTS = {
    "github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "gitlab.com",
    "duckdb.org",
    "crates.io",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "npmjs.com",
    "cran.r-project.org",
    "repo1.maven.org",
    "apache.org",
    "python.org",
    "rust-lang.org",
    "nodejs.org",
    "go.dev",
    "golang.org",
    "huggingface.co",
}
NEVER_TRUSTED_SUFFIXES = ("github.io",)

BINARY_EXTENSIONS = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".appimage",
    ".apk",
    ".bat",
    ".bin",
    ".cmd",
    ".cpl",
    ".deb",
    ".dll",
    ".dmg",
    ".dylib",
    ".elf",
    ".exe",
    ".hta",
    ".iso",
    ".jar",
    ".lnk",
    ".msi",
    ".msix",
    ".pkg",
    ".ps1",
    ".rar",
    ".rpm",
    ".scr",
    ".sh",
    ".so",
    ".tgz",
    ".vbs",
    ".wsf",
    ".7z",
    ".zip",
    ".duckdb_extension",
)
# Only suspicious when served over plain HTTP (would be too noisy otherwise).
HTTP_ONLY_EXTENSIONS = (".js", ".py", ".pl", ".rb")

DEFAULT_PORTS = {"http": 80, "https": 443, "ftp": 21}

URL_RE = re.compile(
    r"(?:\b(?:https?|ftp)://|(?<![\w./@-])www\.)[^\s<>\"'`|\\{}]+",
    re.IGNORECASE,
)
TRAILING_PUNCT = ".,;:!?*_~'\">"


@dataclasses.dataclass(frozen=True)
class Occurrence:
    url: str
    file: str
    line: int


@dataclasses.dataclass(frozen=True)
class Finding:
    severity: str  # "error" or "warning"
    check: str
    message: str
    url: str
    file: str
    line: int


# --------------------------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------------------------

HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_diff(text):
    """Yield (file, line_number, content) for every added line of a unified diff."""
    current = None
    new_line = 0
    old_left = new_left = 0
    for raw in text.splitlines():
        if old_left > 0 or new_left > 0:
            if raw.startswith("\\"):
                continue
            tag = raw[:1]
            if tag == "+":
                if current is not None:
                    yield current, new_line, raw[1:]
                new_line += 1
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            else:  # context line (" " or empty)
                new_line += 1
                new_left -= 1
                old_left -= 1
            continue
        if raw.startswith("+++ "):
            path = raw[4:].split("\t")[0].strip()
            if path == "/dev/null":
                current = None
            else:
                if path.startswith('"') and path.endswith('"'):
                    path = path[1:-1]
                current = path[2:] if path[:2] in ("a/", "b/") else path
            continue
        m = HUNK_RE.match(raw)
        if m:
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            new_line = int(m.group(2))
            new_left = int(m.group(3)) if m.group(3) is not None else 1
            continue


def git_diff(base):
    cmd = [
        "git",
        "diff",
        "--no-color",
        "--unified=0",
        f"{base}...HEAD",
        "--",
        *SCAN_PATHS,
    ]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def iter_all_files():
    for p in SCAN_PATHS:
        path = Path(p)
        files = sorted(path.rglob("*")) if path.is_dir() else [path]
        for f in files:
            if not f.is_file():
                continue
            try:
                content = f.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for i, line in enumerate(content.splitlines(), start=1):
                yield f.as_posix(), i, line


# --------------------------------------------------------------------------------------------
# URL extraction and normalization
# --------------------------------------------------------------------------------------------


def clean_url(url):
    while url:
        last = url[-1]
        if last in TRAILING_PUNCT:
            url = url[:-1]
        elif last == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        elif last == "]" and url.count("]") > url.count("["):
            url = url[:-1]
        else:
            break
    return url


def extract_urls(line):
    for m in URL_RE.finditer(line):
        url = clean_url(m.group(0))
        rest = url.split("://", 1)[1] if "://" in url[:8] else url[4:]
        if rest.strip("./"):  # need something after the scheme / "www."
            yield url


@dataclasses.dataclass
class ParsedUrl:
    original: str
    scheme: str  # "" for bare www. links
    host: str  # lowercase, no trailing dot, as written (may be Unicode)
    port: object  # int, None, or "invalid"
    path: str
    query: str
    userinfo: str


def parse_url(url):
    has_scheme = "://" in url[:8]
    parts = urllib.parse.urlsplit(url if has_scheme else "http://" + url)
    try:
        host = parts.hostname or ""
    except ValueError:
        host = ""
    host = host.rstrip(".").lower()
    try:
        port = parts.port
    except ValueError:
        port = "invalid"
    return ParsedUrl(
        original=url,
        scheme=parts.scheme.lower() if has_scheme else "",
        host=host,
        port=port,
        path=parts.path,
        query=parts.query,
        userinfo=parts.netloc.rpartition("@")[0],
    )


def ip_of(host):
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    # decimal / hex / octal IPv4 forms that browsers accept, e.g. http://3232235777/
    if re.fullmatch(r"0x[0-9a-f]+|\d{8,10}", host):
        try:
            value = int(host, 0) if host.startswith("0x") else int(host)
            if value < 2**32:
                return ipaddress.IPv4Address(value)
        except ValueError:
            pass
    return None


def host_matches(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def is_trusted_download_host(host):
    if host_matches(host, NEVER_TRUSTED_SUFFIXES):
        return False
    return host_matches(host, TRUSTED_DOWNLOAD_HOSTS)


RESERVED_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "example",
    "test",
    "invalid",
    "localhost",
    "local",
)


def is_local_host(host):
    """Hosts that cannot be reached on the public internet: loopback/private IPs, single-label
    names (e.g. `server`), and reserved example/test domains (RFC 2606/6761)."""
    ip = ip_of(host)
    if ip is not None:
        return not ip.is_global
    return "." not in host or host_matches(host, RESERVED_DOMAINS)


# --------------------------------------------------------------------------------------------
# URLhaus
# --------------------------------------------------------------------------------------------


def http_get(url, timeout, data=None, headers=None):
    req = urllib.request.Request(
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class UrlHaus:
    def __init__(self, timeout, auth_key=None, mirror_url=None):
        self.timeout = timeout
        self.auth_key = auth_key
        self.hosts = set()
        self.urls = set()
        self.loaded_from = None
        self.problems = []
        self.api_cache = {}
        self.api_lookups = 0
        self.api_ok = bool(auth_key)
        self._load_bulk([mirror_url] if mirror_url else URLHAUS_MIRRORS)

    @property
    def available(self):
        return self.loaded_from is not None or self.api_ok

    def _load_bulk(self, sources):
        for src in sources:
            try:
                start = time.time()
                body = http_get(src, self.timeout).decode("utf-8", errors="replace")
            except (urllib.error.URLError, OSError, ValueError) as e:
                self.problems.append(f"could not download URLhaus list from {src}: {e}")
                continue
            hosts, urls = set(), set()
            for line in body.splitlines():
                line = line.strip()
                if not line or line.startswith(("!", "#")):
                    continue
                if line.startswith("||"):
                    entry = line[2:].split("^", 1)[0]
                    urls.add(entry.rstrip("/"))
                elif "/" not in line and " " not in line:
                    hosts.add(line.rstrip("."))
            if len(hosts) + len(urls) < 100:
                self.problems.append(
                    f"URLhaus list from {src} looks truncated ({len(hosts) + len(urls)} entries)"
                )
                continue
            self.hosts, self.urls, self.loaded_from = hosts, urls, src
            print(
                f"URLhaus: loaded {len(urls)} URLs and {len(hosts)} hosts from {src} "
                f"in {time.time() - start:.1f}s",
                file=sys.stderr,
            )
            return

    def _url_keys(self, p):
        host = p.host.strip("[]")
        path = urllib.parse.unquote(p.path) if "%" in p.path else p.path
        keys = {(host + p.path).lower().rstrip("/"), (host + path).lower().rstrip("/")}
        if p.query:
            keys |= {k + "?" + p.query.lower() for k in list(keys)}
        return keys

    def check(self, p):
        """Return a list of (severity, message) tuples."""
        results = []
        if self.loaded_from:
            if p.host in self.hosts or p.host.strip("[]") in self.hosts:
                results.append(
                    (
                        "error",
                        "host is listed on abuse.ch URLhaus (malware distribution)",
                    )
                )
            elif self._url_keys(p) & self.urls:
                results.append(
                    (
                        "error",
                        "URL is listed on abuse.ch URLhaus (malware distribution)",
                    )
                )
        if self.api_ok and not results:
            results.extend(self._api_check(p))
        return results

    def _api(self, endpoint, field, value):
        key = (endpoint, value)
        if key in self.api_cache:
            return self.api_cache[key]
        if self.api_lookups >= URLHAUS_API_MAX_LOOKUPS:
            if self.api_lookups == URLHAUS_API_MAX_LOOKUPS:
                self.problems.append(
                    f"URLhaus API lookups capped at {URLHAUS_API_MAX_LOOKUPS}"
                )
                self.api_lookups += 1
            return None
        self.api_lookups += 1
        try:
            body = http_get(
                f"{URLHAUS_API}/{endpoint}/",
                self.timeout,
                data=urllib.parse.urlencode({field: value}).encode(),
                headers={"Auth-Key": self.auth_key},
            )
            result = json.loads(body)
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.problems.append(f"URLhaus API lookup failed ({endpoint}): {e}")
            self.api_ok = False
            result = None
        self.api_cache[key] = result
        return result

    def _api_check(self, p):
        res = self._api(
            "url", "url", p.original if p.scheme else "http://" + p.original
        )
        if res and res.get("query_status") == "ok":
            status = res.get("url_status", "unknown")
            return [("error", f"URL is known to abuse.ch URLhaus (status: {status})")]
        if (
            p.host
            and not is_trusted_download_host(p.host)
            and not is_local_host(p.host)
        ):
            res = self._api("host", "host", p.host)
            if res and res.get("query_status") == "ok":
                count = res.get("url_count", "?")
                return [
                    (
                        "warning",
                        f"host has {count} malware URL(s) reported on abuse.ch URLhaus",
                    )
                ]
        return []


# --------------------------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------------------------


def binary_extension(path):
    lower = urllib.parse.unquote(path).lower().rstrip("/")
    for ext in BINARY_EXTENSIONS:
        if lower.endswith(ext):
            return ext
    return None


def check_url(p, urlhaus):
    results = []  # (severity, check, message)
    host = p.host

    if urlhaus is not None:
        for sev, msg in urlhaus.check(p):
            results.append((sev, "urlhaus", msg))

    if not host:
        return results

    if "." in p.userinfo.partition(":")[0]:
        # e.g. https://github.com@evil.example/ -- the part before '@' looks like a host name
        results.append(
            (
                "error",
                "userinfo",
                f"misleading userinfo '{p.userinfo}@' before the real host {host}",
            )
        )

    if host_matches(host, SHORTENERS):
        sev = "warning" if host_matches(host, SOFT_SHORTENERS) else "error"
        results.append(
            (sev, "shortener", f"URL shortener ({host}) hides the real destination")
        )

    ip = ip_of(host)
    if ip is not None:
        if ip.is_global:
            results.append(
                ("error", "raw-ip", f"raw IPv{ip.version} address host ({ip})")
            )
    elif not host.isascii():
        results.append(
            ("error", "idn", f"internationalized (non-ASCII) host name ({host})")
        )
    elif any(label.startswith("xn--") for label in host.split(".")):
        try:
            decoded = host.encode("ascii").decode("idna")
        except UnicodeError:
            decoded = "?"
        results.append(("error", "punycode", f"punycode host ({host} = {decoded})"))

    if p.port == "invalid":
        pass  # placeholders such as :⟨port⟩
    elif (
        p.port is not None
        and p.port != DEFAULT_PORTS.get(p.scheme or "http")
        and not is_local_host(host)
    ):
        results.append(("warning", "port", f"non-default port {p.port}"))

    ext = binary_extension(p.path)
    plain = p.scheme in ("http", "ftp")
    if ext and not is_local_host(host):
        if plain:
            results.append(
                ("error", "binary", f"{ext} download over unencrypted {p.scheme}://")
            )
        elif not is_trusted_download_host(host):
            results.append(
                (
                    "warning",
                    "binary",
                    f"{ext} download from non-allowlisted host {host}",
                )
            )
    elif plain and not is_local_host(host):
        lower = p.path.lower()
        for ext in HTTP_ONLY_EXTENSIONS:
            if lower.endswith(ext):
                results.append(
                    (
                        "warning",
                        "binary",
                        f"{ext} script over unencrypted {p.scheme}://",
                    )
                )
    return results


def scan(lines, urlhaus):
    findings = []
    seen = set()
    n_urls = 0
    for file, line_no, content in lines:
        for url in extract_urls(content):
            n_urls += 1
            p = parse_url(url)
            for sev, check, msg in check_url(p, urlhaus):
                key = (file, line_no, url, check)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(Finding(sev, check, msg, url, file, line_no))
    return findings, n_urls


# --------------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------------


def gh_escape_data(s):
    return s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def gh_escape_prop(s):
    return gh_escape_data(s).replace(":", "%3A").replace(",", "%2C")


def md_escape(s):
    return s.replace("|", "\\|").replace("`", "'").replace("\n", " ")


def markdown_report(findings, n_urls, urlhaus_status, run_url=None):
    """Markdown report. URLs are rendered as code spans so they are not clickable."""
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    if errors:
        verdict = f"\N{CROSS MARK} {len(errors)} error(s), {len(warnings)} warning(s)"
    elif warnings:
        verdict = (
            f"\N{WARNING SIGN}\N{VARIATION SELECTOR-16} {len(warnings)} warning(s)"
        )
    else:
        verdict = "\N{WHITE HEAVY CHECK MARK} No findings"
    out = ["## URL check", "", f"**{verdict}** in {n_urls} added URL(s)."]
    if urlhaus_status == "UNAVAILABLE":
        out += [
            "",
            "> [!WARNING]",
            "> The URLhaus malware list could not be loaded, so URLs were **not** checked against it.",
        ]
    for title, group in (("Errors", errors), ("Warnings", warnings)):
        if not group:
            continue
        out += [
            "",
            f"### {title}",
            "",
            "| Check | Location | URL | Details |",
            "|---|---|---|---|",
        ]
        for f in group:
            out.append(
                f"| {f.check} | `{md_escape(f.file)}:{f.line}` | "
                f"`{md_escape(f.url)}` | {md_escape(f.message)} |"
            )
    footer = f"URLhaus: {md_escape(urlhaus_status)}"
    if run_url:
        footer += f" · [workflow run]({run_url})"
    out += ["", f"<sub>{footer}</sub>"]
    return "\n".join(out)


def report(findings, n_urls, urlhaus_status):
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    print(f"Scanned {n_urls} URL occurrence(s). URLhaus: {urlhaus_status}")
    for title, group in (("ERRORS", errors), ("WARNINGS", warnings)):
        if not group:
            continue
        print(f"\n{title} ({len(group)}):")
        for f in group:
            print(f"  {f.file}:{f.line}: [{f.check}] {f.message}\n      {f.url}")
    print(f"\nSummary: {len(errors)} error(s), {len(warnings)} warning(s)")

    if os.environ.get("GITHUB_ACTIONS"):
        for f in findings:
            print(
                f"::{f.severity} file={gh_escape_prop(f.file)},line={f.line},"
                f"title={gh_escape_prop('URL check: ' + f.check)}::{gh_escape_data(f.message + ': ' + f.url)}"
            )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(markdown_report(findings, n_urls, urlhaus_status) + "\n\n")
    return errors


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument(
        "--diff-file", help="unified diff to scan (only added lines are checked)"
    )
    src.add_argument(
        "--all-files",
        action="store_true",
        help="scan the full current contents of the paths",
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="base ref for git diff mode (default: origin/main)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60,
        help="network timeout in seconds (default: 60)",
    )
    parser.add_argument(
        "--no-urlhaus",
        action="store_true",
        help="skip the URLhaus check (offline mode)",
    )
    parser.add_argument(
        "--urlhaus-list", help="override URL of the URLhaus-derived bulk list"
    )
    parser.add_argument(
        "--require-urlhaus",
        action="store_true",
        help="exit with status 2 if no URLhaus data could be loaded",
    )
    parser.add_argument(
        "--markdown-out",
        help="also write the Markdown report (e.g. for the PR comment) to this file",
    )
    args = parser.parse_args()

    if args.all_files:
        lines = list(iter_all_files())
    else:
        if args.diff_file:
            text = Path(args.diff_file).read_text(encoding="utf-8", errors="replace")
        else:
            try:
                text = git_diff(args.base)
            except subprocess.CalledProcessError as e:
                print(f"git diff failed: {e.stderr.strip()}", file=sys.stderr)
                return 3
        lines = list(parse_diff(text))

    urlhaus = None
    if args.no_urlhaus:
        urlhaus_status = "skipped (--no-urlhaus)"
    else:
        urlhaus = UrlHaus(
            args.timeout, os.environ.get("URLHAUS_AUTH_KEY") or None, args.urlhaus_list
        )

    findings, n_urls = scan(lines, urlhaus)

    if urlhaus is not None:
        parts = []
        if urlhaus.loaded_from:
            parts.append(
                f"bulk list {urlhaus.loaded_from} ({len(urlhaus.urls)} URLs, {len(urlhaus.hosts)} hosts)"
            )
        if urlhaus.auth_key:
            parts.append(
                f"query API {'ok' if urlhaus.api_ok else 'FAILED'} ({urlhaus.api_lookups} lookups)"
            )
        urlhaus_status = "; ".join(parts) if parts else "UNAVAILABLE"
        for problem in urlhaus.problems:
            print(f"WARNING: {problem}", file=sys.stderr)
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning title=URLhaus::{gh_escape_data(problem)}")
        if not urlhaus.available:
            print(
                "WARNING: URLhaus data unavailable, malware URL check was NOT performed",
                file=sys.stderr,
            )

    errors = report(findings, n_urls, urlhaus_status)
    if args.markdown_out:
        run_url = None
        if os.environ.get("GITHUB_RUN_ID"):
            run_url = (
                f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
            )
        Path(args.markdown_out).write_text(
            markdown_report(findings, n_urls, urlhaus_status, run_url) + "\n",
            encoding="utf-8",
        )
    if errors:
        return 1
    if args.require_urlhaus and (urlhaus is None or not urlhaus.available):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
