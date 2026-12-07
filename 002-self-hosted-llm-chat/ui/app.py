"""Streamlit chat UI for any OpenAI-compatible server (vLLM, llama.cpp, Ollama, ...).

Configuration (environment):
  LLM_API_URL   base URL of the server, e.g. http://vllm:8000   (default http://localhost:8000)
  LLM_API_KEY   optional bearer token, if the server was started with --api-key
  SYSTEM_PROMPT optional system message
"""
import json
import os
import time

import requests
import streamlit as st

API_URL = os.environ.get("LLM_API_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "")
SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT", "You are a helpful, concise assistant.")
HEADERS = {"Authorization": "Bearer " + API_KEY} if API_KEY else {}

st.set_page_config(page_title="Self-hosted LLM chat", page_icon="💬", layout="centered")


@st.cache_data(ttl=10, show_spinner=False)
def server_status():
    """Returns (healthy, [model ids], error)."""
    try:
        requests.get(API_URL + "/health", headers=HEADERS, timeout=3).raise_for_status()
        models = requests.get(API_URL + "/v1/models", headers=HEADERS, timeout=5).json()
        return True, [m["id"] for m in models.get("data", [])], ""
    except requests.RequestException as e:
        return False, [], str(e)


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
                delta = choice.get("delta", {}).get("content")
                if delta:
                    if "first_token" not in stats:
                        stats["first_token"] = time.time() - start
                    yield delta
    stats["total"] = time.time() - start


healthy, models, error = server_status()

with st.sidebar:
    st.header("Server")
    st.caption(API_URL)
    if healthy:
        st.success("online")
    else:
        st.error("offline: the model may still be loading")
        st.caption(error[:200])
    if st.button("Refresh"):
        server_status.clear()
        st.rerun()
    model = st.selectbox("Model", models or ["(none)"], disabled=not models)
    temperature = st.slider("Temperature", 0.0, 1.5, 0.7, 0.05)
    max_tokens = st.slider("Max new tokens", 32, 1024, 256, 32)
    if st.button("Clear chat"):
        st.session_state.messages = []
        st.rerun()
    if "last_stats" in st.session_state:
        s = st.session_state.last_stats
        st.divider()
        st.caption("Last reply")
        col1, col2 = st.columns(2)
        col1.metric("First token", "{:.1f}s".format(s.get("first_token", 0)))
        tps = s.get("tokens", 0) / s["total"] if s.get("total") else 0
        col2.metric("Tokens/s", "{:.1f}".format(tps))

st.title("Self-hosted LLM chat")
st.caption("Your prompts stay on your own machine: no API keys, no per-token billing.")

if "messages" not in st.session_state:
    st.session_state.messages = []

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

if prompt := st.chat_input("Ask something", disabled=not healthy):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        stats = {}
        convo = [{"role": "system", "content": SYSTEM_PROMPT}] + st.session_state.messages
        try:
            reply = st.write_stream(stream_chat(model, convo, temperature, max_tokens, stats))
        except (requests.RequestException, RuntimeError) as e:
            reply = ""
            st.error("Request failed: {}".format(e))
    if reply:
        st.session_state.messages.append({"role": "assistant", "content": reply})
        st.session_state.last_stats = stats
        st.rerun()
