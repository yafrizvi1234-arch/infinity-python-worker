import os
import time
import urllib.parse
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel
from curl_cffi import requests

app = FastAPI()

class VisitRequest(BaseModel):
    targetUrl: str
    countryCode: str

@app.post("/visit")
def visit_target(req: VisitRequest, x_api_key: str = Header(None)):
    if x_api_key != os.getenv("WORKER_API_KEY"):
        raise HTTPException(status_code=401, detail="Unauthorized")

    # ইউজারনেমে কমা (,) থাকায় URL-encode করা হচ্ছে যাতে প্রক্সি ঠিকমতো রিড করে
    proxy_user = urllib.parse.quote(os.getenv('PROXY_USERNAME', ''), safe='')
    proxy_pass = urllib.parse.quote(os.getenv('PROXY_PASSWORD', ''), safe='')
    proxy_host = os.getenv('PROXY_HOST')
    proxy_port = os.getenv('PROXY_PORT')
    
    proxy_url = f"http://{proxy_user}:{proxy_pass}@{proxy_host}:{proxy_port}"
    start_time = time.time()

    try:
        res = requests.get(
            req.targetUrl,
            proxies={"http": proxy_url, "https": proxy_url},
            impersonate="chrome110",
            headers={
                "Connection": "close"  # প্রতিবার নতুন TCP কানেকশন -> নতুন আইপি
            },
            timeout=40,
            allow_redirects=True
        )
        
        latency = int((time.time() - start_time) * 1000)
        
        # টেস্ট করার জন্য ipwho.is ব্যবহার করলে আইপি ডিটেইলস দেখাবে
        debug_info = "Hidden"
        if "ipwho.is" in req.targetUrl:
            try:
                debug_info = res.json()
            except Exception:
                debug_info = res.text

        return {
            "status": "success",
            "httpStatus": res.status_code,
            "latencyMs": latency,
            "proxy_ip_details": debug_info
        }
    except Exception as e:
        return {
            "status": "failed", 
            "error": str(e)
        }

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
