> **Historical Note (Milestone 2 Archive):** This document describes the early Milestone 2 echo endpoint (`POST /chat` echoing `You typed: ...`). For the current architecture (Ollama `qwen3:8b`, SQLite persistence, Hybrid FTS5 + Qdrant RAG, and human-approved file/research proposals), see `README.md` and `docs/LEARNING_GUIDE.md`.



# Milestone 2 — Streamlit Connected to FastAPI

## Outcome

A working local chat demonstration:

Browser → Streamlit → HTTP request → Uvicorn/FastAPI → echo reply

No LLM is connected yet.

Confirmed:
- Streamlit chat and temporary message history work.
- Clear chat empties the message history.
- FastAPI /health responds successfully.
- Automated health and chat tests pass.
- Streamlit obtains its reply from FastAPI.
- Stopping Uvicorn causes the expected frontend error.
- Restarting Uvicorn restores successful chat.

Latest automated test result:
  2 passed in 0.18s

## Working directory and environment

```bash
cd ~/second-brain-app
source .venv/bin/activate
```

Confirmed Python:
  ~/second-brain-app/.venv/bin/python

Reported project Python version:
  3.12.16

## Dependencies added during this milestone

```bash
uv pip install fastapi uvicorn httpx pytest
uv pip install httpx2
```

HTTPX2 is used by the frontend.
Keep HTTPX installed for the existing TestClient setup.

## Directory creation

```bash
mkdir -p frontend backend tests
```

Some directories already existed; mkdir -p safely preserves them.

## File: backend/main.py

```python
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI()


class ChatRequest(BaseModel):
    message: str


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/chat")
def chat(request: ChatRequest):
    return {"reply": f"You said: {request.message}"}
```

## File: tests/test_health.py

```python
from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)


def test_health():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_chat():
    response = client.post(
        "/chat",
        json={"message": "Hello"},
    )

    assert response.status_code == 200
    assert response.json() == {"reply": "You said: Hello"}
```

Run tests from the application directory:

```bash
python -m pytest tests/test_health.py -q
```

Confirmed:
  2 passed in 0.18s

Troubleshooting encountered:
- NameError: name 'client' is not defined.
- Cause: the test file lacked its TestClient initialization.
- Fix: restore imports and client = TestClient(app).

## File: frontend/app.py

```python
import httpx2
import streamlit as st

st.title("Second Brain")
st.caption("Backend echo demonstration — no AI model connected.")

if "messages" not in st.session_state:
    st.session_state.messages = []

if st.button("Clear chat"):
    st.session_state.messages = []

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.write(message["content"])

prompt = st.chat_input("Type a message")

if prompt:
    st.session_state.messages.append(
        {"role": "user", "content": prompt}
    )

    with st.chat_message("user"):
        st.write(prompt)

    try:
        backend_response = httpx2.post(
            "http://127.0.0.1:8000/chat",
            json={"message": prompt},
            timeout=10.0,
            trust_env=False,
        )
        backend_response.raise_for_status()
        reply = backend_response.json()["reply"]

    except httpx2.HTTPError:
        st.error(
            "Could not get a reply from the backend. "
            "Check that Uvicorn is running."
        )

    else:
        st.session_state.messages.append(
            {"role": "assistant", "content": reply}
        )

        with st.chat_message("assistant"):
            st.write(reply)
```

## Start the backend

In one terminal, activate .venv and run:

```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Manual health check:

```text
http://127.0.0.1:8000/health
```

Expected:

```json
{"status":"ok"}
```

This command does not enable automatic backend code reloading.
After backend code changes, stop and restart Uvicorn.

## Start the frontend

In another terminal, activate .venv and run:

```bash
python -m streamlit run frontend/app.py \
  --server.address=127.0.0.1 \
  --server.port=8501 \
  --browser.gatherUsageStats=false
```

Browser address:

```text
http://127.0.0.1:8501
```

Do not launch duplicate servers on the same port.
Control+C stops a server in its terminal.

## Manual tests completed

1. Submit a message.
   Result: "You said: ..." appears.

2. Check the backend request log.
   Successful operation was confirmed during connection testing.

3. Stop Uvicorn with Control+C and submit a message.
   Result:
   "Could not get a reply from the backend.
   Check that Uvicorn is running."

4. Restart Uvicorn and submit another message.
   Result: normal echo restored.

## Learning notes

- Streamlit provides the interface.
- FastAPI defines endpoint behavior.
- Uvicorn receives network requests and serves the FastAPI application.
- TestClient tests FastAPI directly without a running Uvicorn server.
- Pydantic BaseModel defines and validates incoming data.
- HTTPX2 sends the frontend's HTTP requests.
- Session state stores temporary chat history in memory.
- Clear chat empties the message list; it does not reset the entire session.
- Chat history is not yet saved to disk.

## Not implemented yet

- Ollama or AI integration.
- Persistent conversations.
- Authentication.
- Project/file access and approval tools.
- Retrieval and vector database.
- Internet research.
- Backups and automatic startup.
- Independent verification of listening interfaces.

Do not introduce personal project data yet.

## Next milestone

Install Ollama, verify its local service, and test a downloaded local model
independently. Then connect FastAPI to that model.

Teaching style:
One small action at a time, explain commands, verify results,
and preserve commands and learning notes.