import asyncio
import hmac
import os
import re
import shutil
import signal
import tempfile
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import nodriver as uc
from nodriver.cdp import emulation as cdp_emulation
from nodriver.cdp import fetch as cdp_fetch
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(title="Infinity Browser Worker - nodriver")

PROXY_HOST = os.getenv("PROXY_HOST", "").strip()
PROXY_PORT = os.getenv("PROXY_PORT", "").strip()
PROXY_USER = os.getenv("PROXY_USERNAME", "").strip()
PROXY_PASS = os.getenv("PROXY_PASSWORD", "").strip()
WORKER_API_KEY = os.getenv("WORKER_API_KEY", "").strip()
MAX_CONCURRENT = max(1, int(os.getenv("PROXY_MAX_CONCURRENT", "1")))
VISIT_TIMEOUT_SEC = max(15, int(os.getenv("VISIT_TIMEOUT_SEC", "45")))
COOLDOWN_AFTER_VISIT_SEC = max(1.0, float(os.getenv("COOLDOWN_AFTER_VISIT_SEC", "1")))
_semaphore = asyncio.Semaphore(MAX_CONCURRENT)

COUNTRY_TZ = {
    "US": "America/New_York",
    "AE": "Asia/Dubai",
    "GB": "Europe/London",
    "CA": "America/Toronto",
    "AU": "Australia/Sydney",
    "DE": "Europe/Berlin",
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
}


class VisitRequest(BaseModel):
    targetUrl: str
    countryCode: str = "US"


def _log(msg: str) -> None:
    print(msg, flush=True)


def _cleanup_stray_chrome() -> None:
    """Kill leftover headless Chrome processes without needing procps/pkill."""
    if MAX_CONCURRENT != 1:
        return
    my_pid = os.getpid()
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == my_pid:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().decode("utf-8", errors="ignore")
                if ("chrome" in cmd or "chromium" in cmd) and (
                    "--headless" in cmd or "--remote-debugging-port" in cmd
                ):
                    os.kill(pid, signal.SIGKILL)
            except Exception:
                continue
    except Exception:
        pass


def _build_proxy_user(country_code: str) -> str:
    cc = country_code.lower()
    if "-country-" in PROXY_USER:
        prefix = PROXY_USER.split("-country-")[0]
        return f"{prefix}-country-{cc}"
    return f"{PROXY_USER}-country-{cc}"


def _extract_ip(html: str) -> Optional[str]:
    try:
        m = re.search(r'"ip"\s*:\s*"([^"]+)"', html)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def _has_proxy_config() -> bool:
    return bool(PROXY_HOST and PROXY_PORT and PROXY_USER and PROXY_PASS)


def _is_valid_target_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def _verify_worker_key(provided: Optional[str]) -> bool:
    if not WORKER_API_KEY:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.strip(), WORKER_API_KEY)


async def _setup_proxy_auth(tab, username: str, password: str) -> None:
    """Attach non-blocking CDP proxy auth handlers to an active nodriver tab."""
    if tab is None or not hasattr(tab, "add_handler") or not hasattr(tab, "send"):
        return

    async def on_auth_required(event: cdp_fetch.AuthRequired) -> None:
        async def _respond() -> None:
            try:
                await tab.send(
                    cdp_fetch.continue_with_auth(
                        request_id=event.request_id,
                        auth_challenge_response=cdp_fetch.AuthChallengeResponse(
                            response="ProvideCredentials",
                            username=username,
                            password=password,
                        ),
                    )
                )
            except Exception as e:
                _log(f"[auth] continue_with_auth failed: {e}")

        asyncio.create_task(_respond())

    async def on_request_paused(event: cdp_fetch.RequestPaused) -> None:
        async def _resume() -> None:
            try:
                await tab.send(cdp_fetch.continue_request(request_id=event.request_id))
            except Exception as e:
                _log(f"[auth] continue_request failed: {e}")

        asyncio.create_task(_resume())

    tab.add_handler(cdp_fetch.AuthRequired, on_auth_required)
    tab.add_handler(cdp_fetch.RequestPaused, on_request_paused)
    await tab.send(cdp_fetch.enable(handle_auth_requests=True))


async def _run_browser_visit(target_url: str, cc: str) -> Dict[str, Any]:
    proxy_user = _build_proxy_user(cc)
    tz = COUNTRY_TZ[cc]
    chrome_path = shutil.which("google-chrome") or shutil.which("chromium")
    started = time.time()
    browser = None
    user_data_dir = tempfile.mkdtemp(prefix="ir_chrome_")

    try:
        _cleanup_stray_chrome()
        _log(f"[visit] start country={cc} target={target_url}")
        start_kwargs: Dict[str, Any] = {
            "headless": False,
            "sandbox": False,
            "user_data_dir": user_data_dir,
            "browser_args": [
                "--headless=new",
                f"--proxy-server=http://{PROXY_HOST}:{PROXY_PORT}",
                "--proxy-bypass-list=<-loopback>",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-zygote",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                "--disable-crash-reporter",
                "--no-first-run",
                "--no-default-browser-check",
                "--mute-audio",
                "--renderer-process-limit=1",
                "--js-flags=--max-old-space-size=192",
                "--disable-blink-features=AutomationControlled",
                "--lang=en-US",
            ],
        }
        if chrome_path:
            start_kwargs["browser_executable_path"] = chrome_path

        browser = await uc.start(**start_kwargs)
        _log("[visit] chrome started")
        tab = getattr(browser, "main_tab", None) or await browser.get("about:blank")
        await tab.sleep(0.5)

        await _setup_proxy_auth(tab, proxy_user, PROXY_PASS)
        _log("[visit] cdp auth enabled")

        try:
            await tab.send(cdp_emulation.set_timezone_override(timezone_id=tz))
        except Exception as e:
            _log(f"[tz] override failed: {e}")

        _log(f"[visit] navigating to {target_url}")
        tab = await browser.get(target_url)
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

        exit_ip = None
        if "ipwho.is" in target_url:
            try:
                exit_ip = _extract_ip(await tab.get_content())
            except Exception as e:
                _log(f"[exit-ip] self-extract failed: {e}")
        else:
            try:
                ip_tab = await browser.get("https://ipwho.is/")
                await ip_tab.sleep(1)
                ip_html = await ip_tab.get_content()
                exit_ip = _extract_ip(ip_html)
            except Exception as e:
                _log(f"[exit-ip] failed: {e}")

        latency = int((time.time() - started) * 1000)
        _log(f"[visit] success latencyMs={latency} exitIp={exit_ip}")
        return {
            "status": "success",
            "httpStatus": 200,
            "latencyMs": latency,
            "exitIp": exit_ip,
            "countryRequested": cc,
            "finalUrl": target_url,
        }
    except Exception as e:
        latency = int((time.time() - started) * 1000)
        _log(f"[visit] failed latencyMs={latency} err={type(e).__name__}: {e}")
        return {
            "status": "failed",
            "httpStatus": 0,
            "latencyMs": latency,
            "exitIp": None,
            "countryRequested": cc,
            "error": f"{type(e).__name__}: {e}",
            "finalUrl": target_url,
        }
    finally:
        try:
            if browser is not None:
                browser.stop()
        except Exception as e:
            _log(f"[stop] failed: {e}")
        try:
            proc = getattr(browser, "_process", None)
            if proc is not None and proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        _cleanup_stray_chrome()
        shutil.rmtree(user_data_dir, ignore_errors=True)


async def _do_visit(target_url: str, country_code: str) -> Dict[str, Any]:
    if not _has_proxy_config():
        raise HTTPException(
            status_code=500,
            detail="Proxy env missing: PROXY_HOST/PORT/USERNAME/PASSWORD.",
        )
    if not _is_valid_target_url(target_url):
        raise HTTPException(
            status_code=400,
            detail="targetUrl must be a valid http(s) URL.",
        )

    cc = (country_code or "US").strip().upper()
    if cc not in COUNTRY_TZ:
        cc = "US"

    started = time.time()
    try:
        return await asyncio.wait_for(
            _run_browser_visit(target_url, cc),
            timeout=VISIT_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        _cleanup_stray_chrome()
        latency = int((time.time() - started) * 1000)
        _log(f"[visit] timeout after {latency}ms")
        return {
            "status": "failed",
            "httpStatus": 504,
            "latencyMs": latency,
            "exitIp": None,
            "countryRequested": cc,
            "error": f"Worker visit timed out after {VISIT_TIMEOUT_SEC}s.",
            "finalUrl": target_url,
        }


async def _run_queued_visit(target_url: str, country_code: str) -> Dict[str, Any]:
    async with _semaphore:
        try:
            return await _do_visit(target_url, country_code)
        finally:
            await asyncio.sleep(COOLDOWN_AFTER_VISIT_SEC)


@app.api_route("/", methods=["GET", "HEAD"])
async def root() -> Dict[str, Any]:
    return {"ok": True, "service": "infinity-browser-worker-nodriver"}


@app.get("/health")
async def health() -> Dict[str, Any]:
    has_proxy = _has_proxy_config()
    has_key = bool(WORKER_API_KEY)
    return {
        "ok": True,
        "service": "infinity-browser-worker-nodriver",
        "hasProxyConfig": has_proxy,
        "workerApiKeyConfigured": has_key,
        "has_proxy_env": has_proxy,
        "worker_api_key_configured": has_key,
        "maxConcurrent": MAX_CONCURRENT,
        "cooldownSec": COOLDOWN_AFTER_VISIT_SEC,
    }


@app.get("/test-rainproxy")
async def test_rainproxy(
    key: str = Query(default=""),
    country: str = Query(default="US"),
    target: str = Query(default="https://ipwho.is/"),
    x_api_key: Optional[str] = Header(default=None),
):
    if not _verify_worker_key(x_api_key or key):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return await _run_queued_visit(target, country)


@app.post("/visit")
async def visit_target(
    req: VisitRequest,
    x_api_key: Optional[str] = Header(default=None),
):
    if not _verify_worker_key(x_api_key):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return await _run_queued_visit(req.targetUrl, req.countryCode)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "10000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
