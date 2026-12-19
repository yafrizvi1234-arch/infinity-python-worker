import hmac
import logging
import os
import random
import time
import urllib.parse
from typing import Any, Dict, Optional, Tuple

from curl_cffi import requests
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("rainproxy-worker")

app = FastAPI(title="Rainproxy Python Worker - Organic Traffic Pattern")


class VisitRequest(BaseModel):
    targetUrl: str
    countryCode: str = "US"


def _verify_worker_key(provided: Optional[str], configured: Optional[str]) -> bool:
    if not provided or not configured:
        return False
    return hmac.compare_digest(provided.strip(), configured.strip())


def _build_proxy_url(user: str, password: str, host: str, port: str, encode: bool) -> str:
    if encode:
        u = urllib.parse.quote(user, safe="")
        p = urllib.parse.quote(password, safe="")
    else:
        u = user
        p = password
    return f"http://{u}:{p}@{host}:{port}"


def _candidate_usernames(base_user: str, country_code: str) -> list[Tuple[str, str]]:
    candidates: list[Tuple[str, str]] = []
    cc = (country_code or "US").strip().lower()

    if "-country-" in base_user:
        prefix = base_user.split("-country-")[0]
        candidates.append(("single-country", f"{prefix}-country-{cc}"))
    else:
        candidates.append(("append-country", f"{base_user}-country-{cc}"))

    candidates.append(("raw-user", base_user))

    seen = set()
    unique: list[Tuple[str, str]] = []
    for label, val in candidates:
        if val not in seen:
            seen.add(val)
            unique.append((label, val))
    return unique


def _get_organic_headers() -> Dict[str, str]:
    # Modern browser UA pool & TLS fingerprint camouflage for organic human-like traffic patterns
    uats = [
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            '"Chromium";v="123", "Google Chrome";v="123", "Not-A.Brand";v="99"',
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
            None,
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4.1 Safari/605.1.15",
            None,
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.2535.51",
            '"Chromium";v="125", "Microsoft Edge";v="125", "Not-A.Brand";v="99"',
        ),
    ]
    ua, ch = random.choice(uats)

    if "Windows" in ua:
        platform = '"Windows"'
    elif "Macintosh" in ua:
        platform = '"macOS"'
    else:
        platform = '"Linux"'

    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "max-age=0",
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": platform,
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
        "Connection": "close",
    }
    if ch:
        headers["Sec-Ch-Ua"] = ch
    return headers


def _extract_ip_details(res: Any, is_ip_check: bool) -> Any:
    if not is_ip_check:
        return "Hidden"
    try:
        data = res.json()
        if isinstance(data, dict):
            conn = data.get("connection")
            return {
                "ip": data.get("ip"),
                "country": data.get("country"),
                "country_code": data.get("country_code"),
                "city": data.get("city"),
                "isp": conn.get("isp") if isinstance(conn, dict) else conn,
            }
        return data
    except Exception:
        try:
            return res.text[:1000]
        except Exception:
            return None


def _do_get(target_url: str, proxy_url: str, timeout: int = 25):
    # Simulate natural organic pre-navigation human dwell pause (1.2s - 3.8s)
    dwell_sec = random.uniform(1.2, 3.8)
    time.sleep(dwell_sec)

    impersonate_target = "chrome120"
    if "Firefox" in target_url:
        impersonate_target = "chrome110"

    return requests.get(
        target_url,
        proxies={"http": proxy_url, "https": proxy_url},
        impersonate=impersonate_target,
        headers=_get_organic_headers(),
        timeout=timeout,
        allow_redirects=True,
    )


def run_visit(target_url: str, country_code: str) -> Dict[str, Any]:
    proxy_user = os.getenv("PROXY_USERNAME", "").strip()
    proxy_pass = os.getenv("PROXY_PASSWORD", "").strip()
    proxy_host = os.getenv("PROXY_HOST", "").strip()
    proxy_port = os.getenv("PROXY_PORT", "").strip()

    if not all([proxy_user, proxy_pass, proxy_host, proxy_port]):
        raise HTTPException(
            status_code=500,
            detail="Proxy env missing: PROXY_HOST/PORT/USERNAME/PASSWORD.",
        )

    target_url = (target_url or "").strip()
    parsed = urllib.parse.urlparse(target_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="targetUrl must be a valid http(s) URL.")

    country_code = (country_code or "US").strip().upper()
    is_ip_check = ("ipwho.is" in target_url) or ("ipapi.co" in target_url)

    attempts: list[Tuple[str, str]] = []
    for user_label, candidate_user in _candidate_usernames(proxy_user, country_code):
        for enc in (True, False):
            enc_label = "enc" if enc else "raw"
            proxy_url = _build_proxy_url(
                candidate_user, proxy_pass, proxy_host, proxy_port, encode=enc
            )
            attempts.append((f"{user_label}-{enc_label}", proxy_url))

    last_error = "No proxy attempt executed."
    started_all = time.time()

    for mode, proxy_url in attempts:
        t0 = time.time()
        try:
            logger.info(
                "Organic pattern attempt mode=%s country=%s target=%s",
                mode,
                country_code,
                target_url[:140],
            )
            res = _do_get(target_url, proxy_url)
            latency = int((time.time() - t0) * 1000)

            if res.status_code == 407:
                last_error = f"407 Proxy Authentication Required ({mode})"
                logger.warning(last_error)
                continue

            details = _extract_ip_details(res, is_ip_check)
            logger.info(
                "Organic success mode=%s status=%s latency=%sms",
                mode,
                res.status_code,
                latency,
            )
            return {
                "status": "success",
                "httpStatus": res.status_code,
                "latencyMs": latency,
                "proxyMode": mode,
                "countryRequested": country_code,
                "totalElapsedMs": int((time.time() - started_all) * 1000),
                "proxy_ip_details": details,
            }
        except Exception as e:
            last_error = f"{mode}: {type(e).__name__}: {str(e)}"
            logger.warning("Organic attempt failed -> %s", last_error)
            continue

    return {
        "status": "failed",
        "error": last_error,
        "attemptsTried": [m for m, _ in attempts],
        "totalElapsedMs": int((time.time() - started_all) * 1000),
    }


@app.get("/")
def root() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "rainproxy-python-worker-organic",
        "has_proxy_env": bool(os.getenv("PROXY_HOST") and os.getenv("PROXY_USERNAME")),
        "worker_api_key_configured": bool(os.getenv("WORKER_API_KEY")),
    }


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "rainproxy-python-worker-organic",
        "has_proxy_env": bool(
            os.getenv("PROXY_HOST")
            and os.getenv("PROXY_PORT")
            and os.getenv("PROXY_USERNAME")
            and os.getenv("PROXY_PASSWORD")
        ),
        "worker_api_key_configured": bool(os.getenv("WORKER_API_KEY")),
    }


@app.get("/test-rainproxy")
def test_rainproxy(
    key: str = Query(default=""),
    country: str = Query(default="US"),
    target: str = Query(default="https://ipwho.is/"),
    x_api_key: Optional[str] = Header(default=None),
):
    configured_key = os.getenv("WORKER_API_KEY")
    if not configured_key:
        raise HTTPException(status_code=500, detail="WORKER_API_KEY not configured.")
    provided_key = x_api_key or key
    if not hmac.compare_digest(provided_key.strip(), configured_key.strip()):
        raise HTTPException(status_code=401, detail="Unauthorized (wrong key)")
    return run_visit(target, country)


@app.post("/visit")
def visit_target(req: VisitRequest, x_api_key: Optional[str] = Header(default=None)):
    configured_key = os.getenv("WORKER_API_KEY")
    if not configured_key:
        raise HTTPException(status_code=500, detail="WORKER_API_KEY not configured.")
    if not x_api_key or not hmac.compare_digest(x_api_key.strip(), configured_key.strip()):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return run_visit(req.targetUrl, req.countryCode)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
