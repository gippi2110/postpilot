import os, re, hmac, datetime
import requests
from flask import Flask, Response, request, jsonify, render_template_string

app = Flask(__name__)

PLATFORMS = {
    "linkedin": {"limit": 3000, "tone": "professional, insightful, first-person, short paragraphs, 3 relevant hashtags at the end"},
    "github":   {"limit": 65536, "tone": "clear and technical, markdown, concise, includes what/why/next steps"},
}

# ---- Access control: the app can post as you, so it must never be open to the public ----
def check_access():
    """Returns (allowed, message). Needs APP_PASSWORD when online (Vercel) or in live mode."""
    pw = os.environ.get("APP_PASSWORD")
    if not pw:
        if os.environ.get("VERCEL") or os.environ.get("LIVE_MODE") == "1":
            return False, "APP_PASSWORD is not set. Set it before using this app online or in live mode."
        return True, None  # local, simulated use only
    auth = request.authorization
    if auth and hmac.compare_digest((auth.password or "").encode(), pw.encode()):
        return True, None
    return False, None

@app.before_request
def gate():
    allowed, message = check_access()
    if allowed:
        return None
    if message:
        return Response(message, 503)
    return Response("Password required", 401, {"WWW-Authenticate": 'Basic realm="PostPilot"'})

HISTORY = []

def rule_based_draft(idea, platform):
    """Offline fallback so the app works with no API key."""
    idea = idea.strip()
    if not idea:
        return ""
    sentence = idea[0].upper() + idea[1:]
    if not sentence.endswith((".", "!", "?")):
        sentence += "."
    words = [w for w in re.findall(r"[A-Za-z]{5,}", idea)][:3]
    tags = " ".join("#" + w.capitalize() for w in words)
    if platform == "linkedin":
        return f"I'm excited to share an update.\n\n{sentence}\n\nI'd love to hear your thoughts.\n\n{tags}"
    if platform == "github":
        return f"## Update\n\n{sentence}\n\n**Next steps:** review and follow up."
    return sentence

def build_prompt(idea, platform):
    spec = PLATFORMS[platform]
    return (f"Write a {platform} post from this rough idea. Tone: {spec['tone']}. "
            f"Max {spec['limit']} characters. Return only the post text.\n\nIdea: {idea}")

def gemini_draft(prompt):
    """Calls the Gemini API (has a free tier). Needs GEMINI_API_KEY."""
    model = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"], "Content-Type": "application/json"},
        json={"contents": [{"parts": [{"text": prompt}]}]},
        timeout=20,
    )
    if not r.ok:
        try:
            detail = r.json()["error"]["message"]
        except Exception:
            detail = r.text[:150]
        raise RuntimeError(f"Gemini {r.status_code}: {detail}")
    return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()

def anthropic_draft(prompt):
    """Calls the Anthropic API. Needs ANTHROPIC_API_KEY."""
    import anthropic
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    msg = client.messages.create(
        model=os.environ.get("MODEL", "claude-sonnet-4-5"),
        max_tokens=800,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text.strip()

def pick_provider():
    """AI_PROVIDER=gemini|anthropic|offline forces a choice; otherwise use whichever key is set (Gemini first)."""
    forced = os.environ.get("AI_PROVIDER", "").lower()
    if forced in ("gemini", "anthropic", "offline"):
        return forced
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "offline"

def ai_draft(idea, platform):
    provider = pick_provider()
    limit = PLATFORMS[platform]["limit"]
    if provider == "offline":
        return rule_based_draft(idea, platform), "offline"
    try:
        prompt = build_prompt(idea, platform)
        text = gemini_draft(prompt) if provider == "gemini" else anthropic_draft(prompt)
        if not text:
            raise ValueError("empty response")
        return text[:limit], provider
    except Exception as e:
        reason = re.sub(r"[<>&]", "", f"{type(e).__name__}: {e}")[:160]
        return rule_based_draft(idea, platform), f"fallback ({reason})"


LITTLE_RESERVED = re.compile(r"[\\|{}@\[\]()<>*_~]|#(?!\w)")

def escape_little_text(text):
    """LinkedIn reads post text as 'little text': these characters must be backslash-escaped
    or the post is silently cut off. A '#' directly before a word is left alone so hashtags work."""
    return LITTLE_RESERVED.sub(lambda m: "\\" + m.group(0), text)

LINKEDIN_VERSION = os.environ.get("LINKEDIN_API_VERSION", "202605")

# ---- Publishers: simulated by default, real calls only if LIVE_MODE=1 and tokens are set ----
def publish(platform, text):
    if os.environ.get("LIVE_MODE") != "1":
        return {"status": "simulated", "platform": platform, "chars": len(text)}
    if platform == "github":
        tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
        if not tok or not repo:
            return {"status": "error", "detail": "GITHUB_TOKEN / GITHUB_REPO missing"}
        r = requests.post(f"https://api.github.com/repos/{repo}/issues",
            headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            json={"title": text.split("\n")[0][:80].lstrip("# "), "body": text}, timeout=20)
        return {"status": "posted" if r.ok else "error", "code": r.status_code,
                **({} if r.ok else {"detail": r.text[:300]})}
    if platform == "linkedin":
        tok, urn = os.environ.get("LINKEDIN_TOKEN"), os.environ.get("LINKEDIN_AUTHOR_URN")
        if not tok or not urn:
            return {"status": "error", "detail": "LINKEDIN_TOKEN / LINKEDIN_AUTHOR_URN missing"}
        body = {"author": urn, "commentary": escape_little_text(text), "visibility": "PUBLIC",
                "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
                "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False}
        r = requests.post("https://api.linkedin.com/rest/posts",
            headers={"Authorization": f"Bearer {tok}", "X-Restli-Protocol-Version": "2.0.0",
                     "LinkedIn-Version": LINKEDIN_VERSION, "Content-Type": "application/json"},
            json=body, timeout=20)
        return {"status": "posted" if r.ok else "error", "code": r.status_code,
                **({"id": r.headers.get("x-restli-id")} if r.ok else {"detail": r.text[:300]})}
    return {"status": "error", "detail": f"{platform} is not supported"}

PAGE = """
<!doctype html><title>PostPilot</title>
<body style="font-family:sans-serif;max-width:720px;margin:2rem auto">
<h2>PostPilot</h2>
<textarea id="idea" rows="4" style="width:100%" placeholder="Describe what you want to post..."></textarea>
<p>{% for p in platforms %}<label><input type="checkbox" value="{{p}}" checked> {{p}}</label> {% endfor %}</p>
<button onclick="draft()">Draft posts</button>
<div id="out"></div>
<script>
async function draft(){
  const platforms=[...document.querySelectorAll('input:checked')].map(c=>c.value);
  const r=await fetch('/api/draft',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({idea:document.getElementById('idea').value,platforms})});
  const d=await r.json(); const out=document.getElementById('out'); out.innerHTML='';
  if(d.error){out.innerText=d.error;return;}
  for(const [p,v] of Object.entries(d.drafts)){
    out.insertAdjacentHTML('beforeend',`<h4>${p} (${v.source})</h4><textarea id="t-${p}" rows="6" style="width:100%"></textarea>
    <button onclick="approve('${p}')">Approve & post</button> <span id="s-${p}"></span>`);
    document.getElementById('t-'+p).value=v.text;
  }
}
async function approve(p){
  const r=await fetch('/api/post',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({platform:p,text:document.getElementById('t-'+p).value})});
  document.getElementById('s-'+p).innerText=JSON.stringify(await r.json());
}
</script></body>
"""

@app.get("/")
def home():
    return render_template_string(PAGE, platforms=PLATFORMS.keys())

@app.post("/api/draft")
def api_draft():
    data = request.get_json(silent=True) or {}
    idea = (data.get("idea") or "").strip()
    plats = data.get("platforms") or []
    if not idea:
        return jsonify({"error": "idea is required"}), 400
    bad = [p for p in plats if p not in PLATFORMS]
    if bad or not plats:
        return jsonify({"error": f"unknown or missing platforms: {bad}"}), 400
    drafts = {}
    for p in plats:
        text, source = ai_draft(idea, p)
        drafts[p] = {"text": text, "source": source}
    return jsonify({"drafts": drafts})

@app.post("/api/post")
def api_post():
    data = request.get_json(silent=True) or {}
    p, text = data.get("platform"), (data.get("text") or "").strip()
    if p not in PLATFORMS or not text:
        return jsonify({"error": "valid platform and text required"}), 400
    if len(text) > PLATFORMS[p]["limit"]:
        return jsonify({"error": "text exceeds platform limit"}), 400
    result = publish(p, text)
    HISTORY.append({"time": datetime.datetime.now(datetime.timezone.utc).isoformat(), **result})
    return jsonify(result)

@app.get("/api/history")
def history():
    return jsonify(HISTORY)

if __name__ == "__main__":
    app.run(debug=False, port=5000)
