"""
Registration endpoint probe — bounded test against a localhost target.

Each round:
  1. ACCOUNTS_PER_CODE registrations run in parallel against the current
     invite code (CSRF fetch -> POST /register/ -> GET /team/ to scrape
     the new referral code).
  2. The last successfully scraped referral code becomes the invite code
     for the next round.

Concurrency is per-round only — rounds remain sequential because round N+1
depends on round N's referral output.

Usage:
    python register_probe.py
"""

import base64
import random
import re
import time
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlparse

import requests
import urllib3
from bs4 import BeautifulSoup

# localhost HTTPS is almost always a self-signed dev cert — quiet the warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
VERIFY_TLS = False

REGISTER_PATH = "/register/"
DASHBOARD_PATH = "/dashboard/"
INITIAL_INVITE_CODE = "HUQJCVNV"
PASSWORD = "Test1234!"
MIN_ACCOUNTS_PER_CODE = 5
MAX_ACCOUNTS_PER_CODE = 10
NUM_ROUNDS = 2
CONCURRENCY = 8

_print_lock = threading.Lock()


def random_ph_mobile() -> str:
    return "9" + "".join(str(random.randint(0, 9)) for _ in range(9))


def _decode_captcha_from_data_uri(src: str) -> str | None:
    """The captcha img is a base64-encoded SVG that contains the answer
    as plaintext inside a <text> element. Decode and extract it."""
    if not src or not src.startswith("data:image/svg+xml;base64,"):
        return None
    try:
        svg_bytes = base64.b64decode(src.split(",", 1)[1])
        svg = svg_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return None
    inner = BeautifulSoup(svg, "html.parser")
    text_tag = inner.find("text")
    if text_tag:
        return text_tag.get_text(strip=True)
    m = re.search(r">([A-Za-z0-9]{3,10})<", svg)
    return m.group(1) if m else None


def fetch_form_state(
    session: requests.Session,
    base_url: str,
    invite_code: str | None = None,
) -> tuple[str | None, str | None]:
    """Fetch /register/?ref=<invite>, return (csrf token, captcha answer)."""
    params = {"ref": invite_code} if invite_code else None
    r = session.get(base_url + REGISTER_PATH, params=params, timeout=15, verify=VERIFY_TLS)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    csrf_tag = soup.find("input", {"name": "csrfmiddlewaretoken"})
    csrf = csrf_tag["value"] if csrf_tag else None

    captcha_img = soup.find("img", {"id": "captchaImg"})
    captcha = None
    if captcha_img and captcha_img.get("src"):
        captcha = _decode_captcha_from_data_uri(captcha_img["src"])
    return csrf, captcha


def submit(
    session: requests.Session,
    base_url: str,
    csrf: str | None,
    phone: str,
    invitation_code: str,
    captcha: str | None,
) -> requests.Response:
    data = {
        "phone": phone,
        "password": PASSWORD,
        "confirm_password": PASSWORD,
        "invitation_code": invitation_code,
    }
    if csrf:
        data["csrfmiddlewaretoken"] = csrf
    if captcha:
        data["captcha"] = captcha

    referer_url = base_url + REGISTER_PATH
    if invitation_code:
        referer_url += f"?ref={invitation_code}"
    headers = {
        "Referer": referer_url,
        "User-Agent": "register-probe/1.0",
    }
    return session.post(
        referer_url,
        data=data,
        headers=headers,
        allow_redirects=False,
        timeout=15,
        verify=VERIFY_TLS,
    )


def scrape_referral_code(session: requests.Session, base_url: str) -> str | None:
    """Pull the new user's referral code off /dashboard/.

    The dashboard renders an invite modal containing
        <input id="dashRefLink" value="http://.../register/?ref=XXXXXXXX">
    We extract the `ref` query param from that value.
    """
    r = session.get(base_url + DASHBOARD_PATH, timeout=15, allow_redirects=True, verify=VERIFY_TLS)
    if r.status_code != 200:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    tag = soup.find("input", {"id": "dashRefLink"})
    if not tag or not tag.get("value"):
        return None
    parsed = urlparse(tag["value"])
    refs = parse_qs(parsed.query).get("ref")
    return refs[0] if refs else None


def extract_message(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for sel in [".errorlist", ".error", ".messages", ".alert", ".message"]:
        node = soup.select_one(sel)
        if node and node.get_text(strip=True):
            return node.get_text(" ", strip=True)[:200]
    title = soup.find("title")
    return title.get_text(strip=True)[:200] if title else ""


def one_attempt(attempt_id: int, base_url: str, invite_code: str) -> dict:
    """Run a single registration end-to-end. Returns a result dict."""
    result: dict = {
        "attempt": attempt_id,
        "invite": invite_code,
        "status": None,
        "phone": None,
        "captcha": None,
        "ms": None,
        "referral": None,
        "error": None,
        "location": None,
        "retry_after": None,
        "message": None,
    }
    session = requests.Session()
    session.headers.update({"User-Agent": "register-probe/1.0"})

    try:
        csrf, captcha = fetch_form_state(session, base_url, invite_code)
    except requests.RequestException as e:
        result["error"] = f"form fetch: {e}"
        return result
    result["captcha"] = captcha

    phone = random_ph_mobile()
    result["phone"] = phone
    t0 = time.perf_counter()
    try:
        resp = submit(session, base_url, csrf, phone, invite_code, captcha)
    except requests.RequestException as e:
        result["error"] = f"submit: {e}"
        return result
    result["ms"] = (time.perf_counter() - t0) * 1000
    result["status"] = resp.status_code
    result["location"] = resp.headers.get("Location", "")
    result["retry_after"] = resp.headers.get("Retry-After", "")
    if resp.text:
        result["message"] = extract_message(resp.text)

    if resp.status_code in (301, 302, 303, 307, 308):
        try:
            result["referral"] = scrape_referral_code(session, base_url)
        except requests.RequestException as e:
            result["error"] = f"team scrape: {e}"

    return result


def format_result(r: dict) -> str:
    bits = [f"[{r['attempt']:03d}]"]
    if r["phone"]:
        bits.append(f"phone=+63{r['phone']}")
    bits.append(f"pw={PASSWORD}")
    bits.append(f"invite={r['invite']}")
    if r["captcha"]:
        bits.append(f"captcha={r['captcha']}")
    if r["status"] is not None:
        bits.append(f"status={r['status']}")
    if r["ms"] is not None:
        bits.append(f"{r['ms']:.0f}ms")
    if r["location"]:
        bits.append(f"location={r['location']}")
    if r["retry_after"]:
        bits.append(f"retry-after={r['retry_after']}")
    if r["message"]:
        bits.append(f"msg={r['message']!r}")
    if r["referral"]:
        bits.append(f"referral={r['referral']}")
    elif r["status"] in (301, 302, 303, 307, 308):
        bits.append("referral=<not found>")
    if r["error"]:
        bits.append(f"ERROR={r['error']}")
    return "  ".join(bits)


def main() -> int:
    base_url = input("Base URL (e.g. http://127.0.0.1:8000): ").strip().rstrip("/")
    if not base_url:
        print("no URL given, exiting", file=sys.stderr)
        return 1
    if not base_url.startswith(("http://", "https://")):
        base_url = "http://" + base_url

    rounds_raw = input(f"Rounds (0 = infinite, default {NUM_ROUNDS}): ").strip()
    if rounds_raw == "":
        rounds = NUM_ROUNDS
    else:
        try:
            rounds = int(rounds_raw)
        except ValueError:
            print(f"invalid rounds value: {rounds_raw!r}", file=sys.stderr)
            return 1
        if rounds < 0:
            print("rounds must be 0 or positive", file=sys.stderr)
            return 1

    rounds_label = "infinite (Ctrl+C to stop)" if rounds == 0 else str(rounds)
    print(f"\ntarget: {base_url + REGISTER_PATH}")
    print(f"starting invite code: {INITIAL_INVITE_CODE}")
    print(f"{rounds_label} round(s) x {MIN_ACCOUNTS_PER_CODE}-{MAX_ACCOUNTS_PER_CODE} "
          f"accounts per code (randomized), concurrency={CONCURRENCY}\n")

    invite_code = INITIAL_INVITE_CODE
    status_counts: dict[int, int] = {}
    attempt_counter = 0
    round_idx = 0
    rounds_label_total = "inf" if rounds == 0 else str(rounds)

    try:
        while True:
            round_idx += 1
            if rounds != 0 and round_idx > rounds:
                break

            accounts_this_round = random.randint(MIN_ACCOUNTS_PER_CODE,
                                                  MAX_ACCOUNTS_PER_CODE)
            print(f"--- round {round_idx}/{rounds_label_total}  "
                  f"invite={invite_code}  accounts={accounts_this_round} ---")
            round_start = time.perf_counter()

            current_invite = invite_code
            attempt_ids = list(range(attempt_counter + 1,
                                     attempt_counter + 1 + accounts_this_round))
            attempt_counter += accounts_this_round

            last_referral: str | None = None
            results: list[dict] = []

            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                futures = [
                    pool.submit(one_attempt, aid, base_url, current_invite)
                    for aid in attempt_ids
                ]
                for fut in as_completed(futures):
                    r = fut.result()
                    results.append(r)
                    with _print_lock:
                        print(format_result(r))
                    if r["status"] is not None:
                        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

            for r in results:
                if r["referral"]:
                    last_referral = r["referral"]

            round_ms = (time.perf_counter() - round_start) * 1000
            print(f"   round {round_idx} done in {round_ms:.0f}ms  "
                  f"({accounts_this_round} attempts, "
                  f"{sum(1 for r in results if r['referral'])} referrals scraped)")

            if last_referral:
                invite_code = last_referral
            else:
                print(f"!! round {round_idx} produced no referral code; reusing {invite_code}")
    except KeyboardInterrupt:
        print("\n^C — stopping after current round")

    print("\nstatus code summary:")
    for code, count in sorted(status_counts.items()):
        print(f"  {code}: {count}")
    print(f"rounds completed: {round_idx - 1 if rounds == 0 else min(round_idx - 1, rounds)}")
    print(f"final invite code in chain: {invite_code}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
