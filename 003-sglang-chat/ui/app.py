"""SGLang Chat: a Streamlit UI for any OpenAI-compatible server, styled for project 003.

It identifies the engine behind the API (SGLang via /server_info, vLLM via /version) and shows
it in the header, so you always know what is serving the model.

Configuration (environment):
  LLM_API_URL   base URL of the server, e.g. http://sglang:30000   (default http://localhost:30000)
  LLM_API_KEY   optional bearer token, if the server was started with --api-key
  SYSTEM_PROMPT optional system message
"""
import html
import json
import os
import time

import requests
import streamlit as st

API_URL = os.environ.get("LLM_API_URL", "http://localhost:30000").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "")
SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT", "You are a helpful, concise assistant.")
HEADERS = {"Authorization": "Bearer " + API_KEY} if API_KEY else {}

SUGGESTIONS = [
    ("☸️", "Explain a Kubernetes Deployment in 3 bullet points"),
    ("⛵", "What does a Helm chart contain?"),
    ("🧠", "What is a KV cache in an LLM?"),
    ("⚡", "Why does continuous batching speed up LLM serving?"),
]

st.set_page_config(page_title="SGLang Chat", page_icon="⚡", layout="centered")

# Styling uses Streamlit's stable data-testid hooks; the colors come from .streamlit/config.toml.
st.markdown(
    """
    <style>
      header[data-testid="stHeader"] { background: transparent; }
      .block-container { padding-top: 2.2rem; max-width: 820px; }
      .hero {
        border: 1px solid rgba(249,115,22,.35);
        background: radial-gradient(120% 140% at 0% 0%, rgba(249,115,22,.18) 0%, rgba(20,27,38,.9) 55%);
        border-radius: 16px; padding: 1.1rem 1.3rem 1rem; margin-bottom: 1.2rem;
      }
      .hero h1 { font-size: 1.65rem; margin: 0 0 .15rem; padding: 0; letter-spacing: -.01em; }
      .hero p  { margin: 0 0 .75rem; color: #9AA4B5; font-size: .92rem; }
      .pills { display: flex; flex-wrap: wrap; gap: .4rem; }
      .pill {
        font-size: .76rem; padding: .18rem .6rem; border-radius: 999px;
        background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.10); color: #CBD3E1;
        white-space: nowrap;
      }
      .pill.ok   { color: #4ADE80; border-color: rgba(74,222,128,.35); background: rgba(74,222,128,.08); }
      .pill.down { color: #F87171; border-color: rgba(248,113,113,.35); background: rgba(248,113,113,.08); }
      .pill.accent { color: #FDBA74; border-color: rgba(249,115,22,.45); background: rgba(249,115,22,.10); }
      .welcome { text-align: center; margin: 1.6rem 0 1rem; }
      .welcome .big { font-size: 2.2rem; }
      .welcome h3 { margin: .3rem 0 .2rem; }
      .welcome p { color: #9AA4B5; margin: 0; }
      [data-testid="stChatMessage"] {
        border-radius: 14px; padding: .65rem .85rem;
        background: rgba(255,255,255,.025); border: 1px solid rgba(255,255,255,.05);
      }
      .msg-stats { color: #7D8799; font-size: .74rem; margin-top: -.35rem; padding-left: 3rem; }
      section[data-testid="stSidebar"] h3 { font-size: .78rem; text-transform: uppercase;
        letter-spacing: .08em; color: #7D8799; margin: 1.1rem 0 .4rem; }
      .side-brand { font-size: 1.15rem; font-weight: 700; margin-bottom: .2rem; }
      .side-foot { color: #6B7385; font-size: .74rem; margin-top: 1.5rem; }
    </style>
    """,
    unsafe_allow_html=True,
)


# ------------------------------------------------------------------ server --

@st.cache_data(ttl=10, show_spinner=False)
def server_status():
    """Returns (healthy, [model ids], engine info dict, error)."""
    try:
        requests.get(API_URL + "/health", headers=HEADERS, timeout=3).raise_for_status()
        models = requests.get(API_URL + "/v1/models", headers=HEADERS, timeout=5).json()
        ids = [m["id"] for m in models.get("data", [])]
    except requests.RequestException as e:
        return False, [], {}, str(e)
    return True, ids, engine_info(), ""


def engine_info():
    """Identify the engine: SGLang exposes /server_info, vLLM exposes /version."""
    try:
        r = requests.get(API_URL + "/server_info", headers=HEADERS, timeout=3)
        if r.ok:
            d = r.json()
            return {"name": "SGLang", "version": d.get("version"), "device": d.get("device"),
                    "dtype": d.get("dtype"), "context": d.get("context_length"),
                    "pool": d.get("max_total_num_tokens")}
        r = requests.get(API_URL + "/version", headers=HEADERS, timeout=3)
        if r.ok:
            return {"name": "vLLM", "version": r.json().get("version")}
    except (requests.RequestException, ValueError):
        pass
    return {"name": "OpenAI-compatible server"}


def stream_chat(model, messages, temperature, max_tokens, stats):
    """Yield content tokens from /v1/chat/completions (server-sent events)."""
    body = {"model": model, "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens, "stream": True,
            "stream_options": {"include_usage": True}}
    start = time.time()
    with requests.post(API_URL + "/v1/chat/completions", json=body, headers=HEADERS,
                       stream=True, timeout=(5, 600)) as resp:
        if resp.status_code != 200:
            raise RuntimeError("server returned {}: {}".format(resp.status_code, resp.text[:500]))
        for line in resp.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data: "):
                continue
            data = line[len("data: "):]
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("usage"):
                stats["tokens"] = chunk["usage"].get("completion_tokens", 0)
            for choice in chunk.get("choices", []):
                delta = (choice.get("delta") or {}).get("content")
                if delta:
                    if "first_token" not in stats:
                        stats["first_token"] = time.time() - start
                    yield delta
    stats["total"] = time.time() - start


def human_tokens(n):
    if not n:
        return None
    return "{}k".format(round(n / 1024)) if n >= 1024 else str(n)


def stats_line(s):
    if not s or not s.get("tokens"):
        return ""
    gen = s["total"] - s.get("first_token", 0)
    tps = (s["tokens"] - 1) / gen if s["tokens"] > 1 and gen > 0 else 0
    return "{} tokens · {:.1f} tok/s · {:.2f}s to first token".format(s["tokens"], tps, s.get("first_token", 0))


# --------------------------------------------------------------------- page --

healthy, models, engine, error = server_status()
if "messages" not in st.session_state:
    st.session_state.messages = []

with st.sidebar:
    st.markdown('<div class="side-brand">⚡ SGLang Chat</div>', unsafe_allow_html=True)

    st.markdown("### Connection")
    if healthy:
        st.success("Online", icon="🟢")
    else:
        st.error("Offline: the model may still be loading", icon="🔴")
        st.caption(error[:200])
    st.code(API_URL, language=None)
    if st.button("Refresh", icon="🔄", width="stretch"):
        server_status.clear()
        st.rerun()

    st.markdown("### Generation")
    model = st.selectbox("Model", models or ["(none)"], disabled=not models)
    temperature = st.slider("Temperature", 0.0, 1.5, 0.7, 0.05,
                            help="Higher is more creative, lower is more focused.")
    max_tokens = st.slider("Max new tokens", 32, 1024, 256, 32)
    with st.expander("System prompt"):
        st.caption(SYSTEM_PROMPT)

    st.markdown("### Session")
    st.caption("{} messages in this chat".format(len(st.session_state.messages)))
    if st.button("New chat", icon="🧹", width="stretch"):
        st.session_state.messages = []
        st.rerun()

    st.markdown('<div class="side-foot">OpenAI-compatible API · prompts stay on your machine</div>',
                unsafe_allow_html=True)

# Header card: status plus what is serving the model.
pills = ['<span class="pill {}">● {}</span>'.format("ok" if healthy else "down",
                                                    "Online" if healthy else "Offline")]
if engine.get("name"):
    label = engine["name"] + (" " + engine["version"] if engine.get("version") else "")
    pills.append('<span class="pill accent">{}</span>'.format(html.escape(label)))
if models:
    pills.append('<span class="pill">{}</span>'.format(html.escape(models[0].split("/")[-1])))
if engine.get("device"):
    pills.append('<span class="pill">{} · {}</span>'.format(
        html.escape(str(engine["device"]).upper()), html.escape(str(engine.get("dtype") or ""))))
if engine.get("context"):
    pills.append('<span class="pill">{} context</span>'.format(human_tokens(engine["context"])))
if engine.get("pool"):
    pills.append('<span class="pill">{} KV pool</span>'.format(human_tokens(engine["pool"])))

st.markdown(
    '<div class="hero"><h1>⚡ SGLang Chat</h1>'
    "<p>A private assistant served by your own inference engine: no API keys, no per-token billing.</p>"
    '<div class="pills">{}</div></div>'.format("".join(pills)),
    unsafe_allow_html=True,
)

# Conversation so far.
for msg in st.session_state.messages:
    with st.chat_message(msg["role"], avatar="🧑‍💻" if msg["role"] == "user" else "⚡"):
        st.markdown(msg["content"])
    if msg.get("stats"):
        st.markdown('<div class="msg-stats">{}</div>'.format(stats_line(msg["stats"])),
                    unsafe_allow_html=True)

# Empty state: a welcome and clickable example prompts.
clicked = None
if not st.session_state.messages:
    st.markdown(
        '<div class="welcome"><div class="big">💬</div><h3>What can I help with?</h3>'
        "<p>Pick an example or type your own question below.</p></div>",
        unsafe_allow_html=True,
    )
    cols = st.columns(2)
    for i, (icon, text) in enumerate(SUGGESTIONS):
        if cols[i % 2].button(text, icon=icon, key="suggest-{}".format(i), width="stretch",
                              disabled=not healthy):
            clicked = text

typed = st.chat_input("Message the model…", disabled=not healthy)
prompt = typed or clicked

if prompt:
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user", avatar="🧑‍💻"):
        st.markdown(prompt)
    with st.chat_message("assistant", avatar="⚡"):
        stats = {}
        convo = [{"role": "system", "content": SYSTEM_PROMPT}] + [
            {"role": m["role"], "content": m["content"]} for m in st.session_state.messages]
        try:
            reply = st.write_stream(stream_chat(model, convo, temperature, max_tokens, stats))
        except (requests.RequestException, RuntimeError) as e:
            reply = ""
            st.error("Request failed: {}".format(e))
    if reply:
        st.session_state.messages.append({"role": "assistant", "content": reply, "stats": stats})
        st.rerun()
