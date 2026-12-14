import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["LIBRARY_DB"] = os.path.join(os.path.dirname(__file__), "test_modes.db")
os.environ.pop("LLM_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)
os.environ.pop("APP_ACCESS_CODE", None)

from fastapi.testclient import TestClient

from app.web import app

def main():
    c = TestClient(app)
    assert c.get("/api/health").json()["ok"] is True
    assert c.get("/").status_code == 200
    r = c.post("/api/ask", json={"question": "بدن انسان چند درصد آب دارد؟", "mode": "fast"})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    for _ in range(60):
        j = c.get(f"/api/job/{job_id}").json()
        if j["status"] == "done":
            break
        time.sleep(0.5)
    assert j["status"] == "done", j
    assert "شصت درصد" in j["answer"], j["answer"]
    assert j["sources"], j
    cid = j["sources"][0]["chunk_id"]
    ch = c.get(f"/api/chunk/{cid}").json()
    assert ch["text"], ch
    r2 = c.post("/api/ask", json={"question": "قیمت بیت‌کوین امروز چقدر است؟", "mode": "deep"})
    job2 = r2.json()["job_id"]
    for _ in range(60):
        j2 = c.get(f"/api/job/{job2}").json()
        if j2["status"] == "done":
            break
        time.sleep(0.5)
    assert j2["status"] == "done" and "پیدا نشد" in j2["answer"], j2
    print("WEB TESTS PASSED")

if __name__ == "__main__":
    main()
