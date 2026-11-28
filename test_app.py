import os, sys, base64
from unittest.mock import patch, MagicMock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "AI_PROVIDER", "LIVE_MODE", "APP_PASSWORD", "VERCEL"]:
    os.environ.pop(k, None)
import app as appmod
from app import app

c = app.test_client()
results = []
def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name)

# ---- basics (offline templates) ----
r = c.get("/")
check("home page loads", r.status_code == 200 and b"PostPilot" in r.data)
check("only linkedin and github offered", b"linkedin" in r.data and b"github" in r.data and b"facebook" not in r.data and b"instagram" not in r.data and b"whatsapp" not in r.data)

r = c.post("/api/draft", json={"idea": "launched my new weather app today", "platforms": ["linkedin", "github"]})
d = r.get_json()
check("draft returns 200", r.status_code == 200)
check("both platforms drafted", set(d["drafts"]) == {"linkedin", "github"})
check("offline source with no keys", all(v["source"] == "offline" for v in d["drafts"].values()))
check("drafts mention the idea", all("weather" in v["text"].lower() for v in d["drafts"].values()))
check("drafts differ per platform", len({v["text"] for v in d["drafts"].values()}) == 2)

# ---- validation ----
check("empty idea rejected", c.post("/api/draft", json={"idea": "", "platforms": ["linkedin"]}).status_code == 400)
check("unknown platform rejected", c.post("/api/draft", json={"idea": "hi", "platforms": ["myspace"]}).status_code == 400)
for gone in ["facebook", "instagram", "whatsapp"]:
    check(f"removed platform rejected: {gone}", c.post("/api/draft", json={"idea": "hi", "platforms": [gone]}).status_code == 400)
check("no platforms rejected", c.post("/api/draft", json={"idea": "hi", "platforms": []}).status_code == 400)
check("bad json rejected", c.post("/api/draft", data="notjson", content_type="text/plain").status_code == 400)

# ---- simulated posting ----
r = c.post("/api/post", json={"platform": "linkedin", "text": "Hello world"})
check("simulated post works", r.status_code == 200 and r.get_json()["status"] == "simulated")
check("over-limit post rejected", c.post("/api/post", json={"platform": "linkedin", "text": "x" * 3001}).status_code == 400)
check("empty post rejected", c.post("/api/post", json={"platform": "linkedin", "text": " "}).status_code == 400)
check("removed platform post rejected", c.post("/api/post", json={"platform": "facebook", "text": "hi"}).status_code == 400)
check("history recorded", len(c.get("/api/history").get_json()) == 1)

# ---- Gemini (mocked, no real network) ----
def fake_gemini_ok(url, **kw):
    m = MagicMock(); m.raise_for_status = lambda: None
    m.json.return_value = {"candidates": [{"content": {"parts": [{"text": "  Gemini wrote this post.  "}]}}]}
    fake_gemini_ok.calls.append((url, kw)); return m
fake_gemini_ok.calls = []

os.environ["GEMINI_API_KEY"] = "test-key"
with patch.object(appmod.requests, "post", side_effect=fake_gemini_ok):
    r = c.post("/api/draft", json={"idea": "shipped a feature", "platforms": ["linkedin"]})
    d = r.get_json()
check("gemini used when key set", d["drafts"]["linkedin"]["source"] == "gemini")
check("gemini text returned and trimmed", d["drafts"]["linkedin"]["text"] == "Gemini wrote this post.")
url, kw = fake_gemini_ok.calls[0]
check("gemini endpoint and model correct", "generativelanguage.googleapis.com" in url and "gemini-2.5-flash:generateContent" in url)
check("gemini key sent in header, not URL", kw["headers"]["x-goog-api-key"] == "test-key" and "test-key" not in url)
check("prompt contains the idea", "shipped a feature" in kw["json"]["contents"][0]["parts"][0]["text"])

os.environ["GEMINI_MODEL"] = "gemini-custom"
with patch.object(appmod.requests, "post", side_effect=fake_gemini_ok):
    c.post("/api/draft", json={"idea": "x", "platforms": ["github"]})
check("GEMINI_MODEL override respected", "gemini-custom:generateContent" in fake_gemini_ok.calls[-1][0])
os.environ.pop("GEMINI_MODEL")

def boom(*a, **k): raise appmod.requests.ConnectionError("no network")
with patch.object(appmod.requests, "post", side_effect=boom):
    d = c.post("/api/draft", json={"idea": "shipped a feature", "platforms": ["linkedin"]}).get_json()
check("gemini failure falls back to templates", d["drafts"]["linkedin"]["source"].startswith("fallback") and "feature" in d["drafts"]["linkedin"]["text"].lower())

def bad_shape(url, **kw):
    m = MagicMock(); m.raise_for_status = lambda: None; m.json.return_value = {"candidates": []}; return m
with patch.object(appmod.requests, "post", side_effect=bad_shape):
    d = c.post("/api/draft", json={"idea": "shipped a feature", "platforms": ["linkedin"]}).get_json()
check("blocked/empty gemini reply falls back", d["drafts"]["linkedin"]["source"].startswith("fallback"))

def too_long(url, **kw):
    m = MagicMock(); m.raise_for_status = lambda: None
    m.json.return_value = {"candidates": [{"content": {"parts": [{"text": "y" * 5000}]}}]}; return m
with patch.object(appmod.requests, "post", side_effect=too_long):
    d = c.post("/api/draft", json={"idea": "x", "platforms": ["linkedin"]}).get_json()
check("long gemini text trimmed to platform limit", len(d["drafts"]["linkedin"]["text"]) == 3000)

os.environ["AI_PROVIDER"] = "offline"
d = c.post("/api/draft", json={"idea": "hello there", "platforms": ["linkedin"]}).get_json()
check("AI_PROVIDER=offline overrides keys", d["drafts"]["linkedin"]["source"] == "offline")
os.environ.pop("AI_PROVIDER"); os.environ.pop("GEMINI_API_KEY")

# ---- access control ----
def basic(pw, user="me"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}

os.environ["VERCEL"] = "1"
r = c.get("/")
check("online without APP_PASSWORD is blocked", r.status_code == 503)
check("online without APP_PASSWORD blocks the api too", c.post("/api/draft", json={"idea": "x", "platforms": ["linkedin"]}).status_code == 503)
os.environ["APP_PASSWORD"] = "secret"
check("password set: no credentials -> 401", c.get("/").status_code == 401 and "Basic" in c.get("/").headers["WWW-Authenticate"])
check("wrong password -> 401", c.get("/", headers=basic("nope")).status_code == 401)
check("right password -> 200", c.get("/", headers=basic("secret")).status_code == 200)
check("api needs password", c.post("/api/post", json={"platform": "linkedin", "text": "hi"}).status_code == 401)
check("api works with password", c.post("/api/post", json={"platform": "linkedin", "text": "hi"}, headers=basic("secret")).status_code == 200)
check("any username accepted", c.get("/", headers=basic("secret", user="anything")).status_code == 200)
os.environ.pop("VERCEL"); os.environ.pop("APP_PASSWORD")
os.environ["LIVE_MODE"] = "1"
check("live mode without APP_PASSWORD is blocked", c.post("/api/post", json={"platform": "github", "text": "hi"}).status_code == 503)

# from here on, a password is set (as it must be online or in live mode)
os.environ["APP_PASSWORD"] = "secret"
H = basic("secret")

# ---- live mode must fail safely with no tokens ----
for k in ["GITHUB_TOKEN", "LINKEDIN_TOKEN"]:
    os.environ.pop(k, None)
for p in ["github", "linkedin"]:
    r = c.post("/api/post", json={"platform": p, "text": "test"}, headers=H)
    check(f"live mode without keys fails safely: {p}", r.status_code == 200 and r.get_json()["status"] == "error")

# ---- LinkedIn text escaping ----
esc = appmod.escape_little_text
check("escapes parentheses", esc("Q3 results (up 40%)") == "Q3 results \\(up 40%\\)")
check("keeps hashtags clickable", esc("great #growth day") == "great #growth day")
check("escapes a lone hash", esc("C# rocks") == "C\\# rocks")
check("escapes underscores, asterisks, brackets", esc("a_b *c* [d]") == "a\\_b \\*c\\* \\[d\\]")
check("escapes backslash once", esc("a\\b") == "a\\\\b")

# ---- live mode request shapes (mocked) ----
os.environ.update({"GITHUB_TOKEN": "t", "GITHUB_REPO": "me/repo", "LINKEDIN_TOKEN": "t2", "LINKEDIN_AUTHOR_URN": "urn:li:person:1"})
ok = MagicMock(ok=True, status_code=201, headers={"x-restli-id": "urn:li:share:99"})
with patch.object(appmod.requests, "post", return_value=ok) as mp:
    g = c.post("/api/post", json={"platform": "github", "text": "## Title\nbody"}, headers=H).get_json()
    check("github posts to issues endpoint", g["status"] == "posted" and mp.call_args[0][0] == "https://api.github.com/repos/me/repo/issues" and mp.call_args[1]["json"]["title"] == "Title")
    check("github sends bearer token", mp.call_args[1]["headers"]["Authorization"] == "Bearer t")
with patch.object(appmod.requests, "post", return_value=ok) as mp:
    l = c.post("/api/post", json={"platform": "linkedin", "text": "Shipped (finally) #launch"}, headers=H).get_json()
    sent = mp.call_args[1]
    check("linkedin uses the Posts API endpoint", mp.call_args[0][0] == "https://api.linkedin.com/rest/posts")
    check("linkedin returns post id", l["status"] == "posted" and l["id"] == "urn:li:share:99")
    check("linkedin author and visibility set", sent["json"]["author"] == "urn:li:person:1" and sent["json"]["visibility"] == "PUBLIC" and sent["json"]["lifecycleState"] == "PUBLISHED")
    check("linkedin commentary escaped, hashtag kept", sent["json"]["commentary"] == "Shipped \\(finally\\) #launch")
    check("linkedin version + protocol headers", sent["headers"]["LinkedIn-Version"] == "202605" and sent["headers"]["X-Restli-Protocol-Version"] == "2.0.0")
bad = MagicMock(ok=False, status_code=401, text="token expired", headers={})
with patch.object(appmod.requests, "post", return_value=bad):
    l = c.post("/api/post", json={"platform": "linkedin", "text": "hi"}, headers=H).get_json()
check("linkedin failure reports code and detail", l["status"] == "error" and l["code"] == 401 and "expired" in l["detail"])

print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
sys.exit(0 if all(ok for _, ok in results) else 1)
