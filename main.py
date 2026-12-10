import os
import uuid
import time
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel
from curl_cffi import requests

app = FastAPI()

class VisitRequest(BaseModel):
    targetUrl: str
    countryCode: str

@app.post("/visit")
def visit_target(req: VisitRequest, x_api_key: str = Header(None)):
    # API Key চেক
    if x_api_key != os.getenv("WORKER_API_KEY"):
        raise HTTPException(status_code=401, detail="Unauthorized")

    # প্রক্সি সেটআপ (প্রতি রিকোয়েস্টে নতুন সেশন তৈরি হবে)
    session_id = str(uuid.uuid4())[:8]
    proxy_user = f"{os.getenv('PROXY_USERNAME')}-country-{req.countryCode.lower()}-session-{session_id}"
    proxy_pass = os.getenv('PROXY_PASSWORD')
    proxy_host = os.getenv('PROXY_HOST')
    proxy_port = os.getenv('PROXY_PORT')
    
    proxy_url = f"http://{proxy_user}:{proxy_pass}@{proxy_host}:{proxy_port}"
    start_time = time.time()

    try:
        # curl_cffi দিয়ে রিকোয়েস্ট (Chrome 110 এর ফিঙ্গারপ্রিন্ট ব্যবহার করবে)
        res = requests.get(
            req.targetUrl,
            proxies={"http": proxy_url, "https": proxy_url},
            impersonate="chrome110", 
            timeout=30,
            allow_redirects=True
        )
        
        latency = int((time.time() - start_time) * 1000)
        return {
            "status": "success",
            "httpStatus": res.status_code,
            "latencyMs": latency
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
