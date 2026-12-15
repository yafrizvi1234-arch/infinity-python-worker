import os
import time
import urllib.parse
import logging
from typing import Optional, Tuple, Dict, Any

from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel
from curl_cffi import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("rainproxy-worker")

app = FastAPI(title="Rainproxy Python Worker")


class VisitRequest(BaseModel):
    targetUrl: str
    countryCode: str = "US"


def _build_proxy_url(
    user: str,
    password: str,
    host: str,
    port: str,
    encode: bool,
) -> str:
    if encode:
        u = urllib.parse.quote(user, safe="")
        p = urllib.parse.quote(password, safe="")
    else:
        u = user
        p = password
    return f"http://{u}:{p}@{host}:{port}"


def _candidate_usernames(base_user: str, country_code: str) -> list[Tuple[str, str]]:
    """
    Rainproxy কখনো কখনো comma-separated country list রিজেক্ট করে।
    তাই প্রথমে হুবহু দেওয়া username, তারপর যদি '-country-' থাকে,
    শুধু এক দেশের username ফলব্যাক হিসেবে চেষ্টা করব।
    """
    candidates: list[Tuple[str, str]] = []
    cc = (country_code or "US").strip().lower()

    # 1. হুবহু দেওয়া username
    candidates.append(("raw-user", base_user))

    # 2. যদি '-country-' থাকে, এক দেশের ভ্যারিয়েন্ট
    if "-country-" in base_user:
        prefix = base_user.split("-country-")[0]
        single = f"{prefix}-country-{cc}"
        candidates.append(("single-country", single))

    # 3. যদি '-country-' না থাকে, ধরে নিই এটা base username
    if "-country-" not in base_user:
        candidates.append(("append-country", f"{base_user}-country-{cc}"))

    # ডুপ্লিকেট বাদ
    seen = set()
    unique: list[Tuple[str, str]] = []
    for label, val in candidates:
        if val not in seen:
            seen.add(val)
            unique.append((label, val))
    return unique


def _extract_ip_details(res: Any, is_ip_check: bool) -> Any:
    if not is_ip_check:
        return "Hidden"
    try:
        data = res.json()
        # ipwho.is সফল হলে success: false আসতে পারে
        if isinstance(data, dict):
            return {
                "ip": data.get("ip"),
                "country": data.get("country"),
                "country_code": data.get("country_code"),
                "city": data.get("city"),
                "isp": (data.get("connection") or {}).get("isp")
                if isinstance(data.get("connection"), dict)
                else data.get("connection"),
            }
        return data
    except Exception:
        try:
            return res.text[:1000]
        except Exception:
            return None


def _do_get(target_url: str, proxy_url: str, timeout: int = 45):
    return requests.get(
        target_url,
        proxies={"http": proxy_url, "https": proxy_url},
        impersonate="chrome110",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/110.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Connection": "close",
        },
        timeout=timeout,
        allow_redirects=True,
    )


@app.get("/")
def root() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "rainproxy-python-worker",
        "has_proxy_env": bool(
            os.getenv("PROXY_HOST")
            and os.getenv("PROXY_USERNAME")
            and os.getenv("PROXY_PASSWORD")
        ),
        "worker_api_key_configured": bool(os.getenv("WORKER_API_KEY")),
    }


@app.get("/health")
def health() -> Dict[str, Any]:
    return {"ok": True}


@app.post("/visit")
def visit_target(req: VisitRequest, x_api_key: Optional[str] = Header(default=None)):
    configured_key = os.getenv("WORKER_API_KEY")
    if not configured_key:
        raise HTTPException(status_code=500, detail="WORKER_API_KEY not configured.")
    if x_api_key != configured_key:
        raise HTTPException(status_code=401, detail="Unauthorized")

    proxy_user = os.getenv("PROXY_USERNAME", "").strip()
    proxy_pass = os.getenv("PROXY_PASSWORD", "").strip()
    proxy_host = os.getenv("PROXY_HOST", "").strip()
    proxy_port = os.getenv("PROXY_PORT", "").strip()

    if not all([proxy_user, proxy_pass, proxy_host, proxy_port]):
        raise HTTPException(
            status_code=500,
            detail="Proxy env missing: PROXY_HOST/PORT/USERNAME/PASSWORD.",
        )

    target_url = req.targetUrl.strip()
    if not target_url.startswith("http://") and not target_url.startswith("https://"):
        raise HTTPException(status_code=400, detail="targetUrl must be http(s).")

    country_code = (req.countryCode or "US").strip().upper()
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
                "Attempt mode=%s country=%s target=%s",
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

            if res.status_code >= 500:
                last_error = f"Upstream HTTP {res.status_code} ({mode})"
                logger.warning(last_error)
                continue

            details = _extract_ip_details(res, is_ip_check)
            logger.info(
                "Success mode=%s status=%s latency=%sms country_detected=%s",
                mode,
                res.status_code,
                latency,
                details.get("country") if isinstance(details, dict) else None,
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
            logger.warning("Attempt failed -> %s", last_error)
            continue

    logger.error("All proxy attempts failed. Last error: %s", last_error)
    return {
        "status": "failed",
        "error": last_error,
        "attemptsTried": [m for m, _ in attempts],
        "totalElapsedMs": int((time.time() - started_all) * 1000),
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
