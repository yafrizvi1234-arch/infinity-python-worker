import asyncio
import json
import os
import re
import time
from typing import Any, Dict, Optional

import nodriver as uc
from nodriver.cdp import fetch as cdp_fetch
from nodriver.cdp import emulation as cdp_emulation
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(title="Infinity Browser Worker - nodriver")

PROXY_HOST = os.getenv("PROXY_HOST", "").strip()
PROXY_PORT = os.getenv("PROXY_PORT", "").strip()
PROXY_USER = os.getenv("PROXY_USERNAME", "").strip()
PROXY_PASS = os.getenv("PROXY_PASSWORD", "").strip()
WORKER_API_KEY = os.getenv("WORKER_API_KEY", "").strip()
MAX_CONCURRENT = int(os.getenv("PROXY_MAX_CONCURRENT", "1"))

_semaphore = asyncio.Semaphore(MAX_CONCURRENT)

# Country code → Chrome timezone (geo-consistency for anti-bot)
COUNTRY_TZ = {
    "US": "America/New_York",
    "GB": "Europe/London",
    "CA": "America/Toronto",
    "AU": "Australia/Sydney",
    "DE": "Europe/Berlin",
    "FR": "Europe/Paris",
    "NL": "Europe/Amsterdam",
    "SE": "Europe/Stockholm",
    "NZ": "Pacific/Auckland",
    "BE": "Europe/Brussels",
    "AT": "Europe/Vienna",
    "IE": "Europe/Dublin",
    "BG": "Europe/Sofia",
    "BR": "America/Sao_Paulo",
    "CL": "America/Santiago",
    "DJ": "Africa/Djibouti",
    "HK": "Asia/Hong_Kong",
    "JP": "Asia/Tokyo",
    "SG": "Asia/Singapore",
    "MM": "Asia/Yangon",
    "AE": "Asia/Dubai",
}


class VisitRequest(BaseModel):
    targetUrl: str
    countryCode: str = "US"


def _build_proxy_user(country_code: str) -> str:
    cc = country_code.lower()
    if "-country-" in PROXY_USER:
        prefix = PROXY_USER.split("-country-")[0]
        return f"{prefix}-country-{cc}"
    return f"{PROXY_USER}-country-{cc}"


async def _setup_proxy_auth(browser, username: str, password: str) -> None:
    """Handle proxy 407 authentication via CDP Fetch.authRequired."""

    async def handler(event: cdp_fetch.AuthRequired) -> None:
        try:
            await browser.connection.send(
                cdp_fetch.continue_with_auth(
                    request_id=event.request_id,
                    auth_challenge_response=cdp_fetch.AuthChallengeResponse(
                        response=cdp_fetch.AuthChallengeResponseResponse.PROVIDE_CREDENTIALS,
                        username=username,
                        password=password,
                    ),
                )
            )
        except Exception as e:
            print(f"[auth] failed: {e}")

    browser.connection.add_handler(cdp_fetch.AuthRequired, handler)
    await browser.connection.send(cdp_fetch.enable(handle_auth_requests=True))


def _extract_ip(html: str) -> Optional[str]:
    try:
        m = re.search(r'"ip"\s*:\s*"([^"]+)"', html)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


async def _do_visit(target_url: str, country_code: str) -> Dict[str, Any]:
    if not all([PROXY_HOST, PROXY_PORT, PROXY_USER, PROXY_PASS]):
        raise HTTPException(
            status_code=500,
            detail="Proxy env missing: PROXY_HOST/PORT/USERNAME/PASSWORD.",
        )

    cc = (country_code or "US").strip().upper()
    proxy_user = _build_proxy_user(cc)
    tz = COUNTRY_TZ.get(cc, "America/New_York")
    started = time.time()

    browser = None
    try:
        browser = await uc.start(
            browser_args=[
                f"--proxy-server=http://{PROXY_HOST}:{PROXY_PORT}",
                "--proxy-bypass-list=<-loopback>",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
                "--lang=en-US",
            ],
            headless=True,
        )

        await _setup_proxy_auth(browser, proxy_user, PROXY_PASS)

        # Match timezone to proxy country (geo-consistency)
        try:
            await browser.connection.send(
                cdp_emulation.set_timezone_override(timezone_id=tz)
            )
        except Exception as e:
            print(f"[tz] override failed: {e}")

        # Navigate to target
        tab = await browser.get(target_url)

        # Human-like dwell: sleep, scroll, sleep
        await tab.sleep(3)
        try:
            await tab.scroll_down(400)
        except Exception:
            pass
        await tab.sleep(2)
        try:
            await tab.scroll_down(300)
        except Exception:
            pass
        await tab.sleep(2)

        # Check exit IP via ipwho.is
        exit_ip = None
        http_status = 200
        try:
            ip_tab = await browser.get("https://ipwho.is/")
            await ip_tab.sleep(1)
            ip_html = await ip_tab.get_content()
            exit_ip = _extract_ip(ip_html)
        except Exception as e:
            print(f"[exit-ip] failed: {e}")

        latency = int((time.time() - started) * 1000)

        return {
            "status": "success",
            "httpStatus": http_status,
            "latencyMs": latency,
            "exitIp": exit_ip,
            "countryRequested": cc,
            "finalUrl": target_url,
        }

    except Exception as e:
        latency = int((time.time() - started) * 1000)
        print(f"[visit] failed: {e}")
        return {
            "status": "failed",
            "httpStatus": 0,
            "latencyMs": latency,
            "exitIp": None,
            "countryRequested": cc,
            "error": str(e),
            "finalUrl": target_url,
        }

    finally:
        try:
            if browser is not None:
                browser.stop()
        except Exception as e:
            print(f"[stop] failed: {e}")


@app.get("/")
async def root() -> Dict[str, Any]:
    return {"ok": True, "service": "infinity-browser-worker-nodriver"}


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "infinity-browser-worker-nodriver",
        "hasProxyConfig": bool(
            PROXY_HOST and PROXY_PORT and PROXY_USER and PROXY_PASS
        ),
        "workerApiKeyConfigured": bool(WORKER_API_KEY),
        "maxConcurrent": MAX_CONCURRENT,
    }


@app.get("/test-rainproxy")
async def test_rainproxy(
    key: str = Query(default=""),
    country: str = Query(default="US"),
    target: str = Query(default="https://ipwho.is/"),
    x_api_key: Optional[str] = Header(default=None),
):
    provided = x_api_key or key
    if WORKER_API_KEY and provided != WORKER_API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")
    async with _semaphore:
        return await _do_visit(target, country)


@app.post("/visit")
async def visit_target(
    req: VisitRequest,
    x_api_key: Optional[str] = Header(default=None),
):
    if WORKER_API_KEY and x_api_key != WORKER_API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")
    async with _semaphore:
        return await _do_visit(req.targetUrl, req.countryCode)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "10000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
