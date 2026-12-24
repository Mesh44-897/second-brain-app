# Ollama Local Setup & Loopback Verification

Date: December 11, 2026
Machine: Apple M4 Pro (24 GB RAM, arm64, macOS 27.2.1)

## 1. Transition from LM Studio
The two previous LM Studio chat models were removed before adopting Ollama. The small bundled embedding model was deliberately preserved:

```bash
lms ls
```

Recorded output:
```text
You have 1 models, taking up 84.11 MB of disk space.

EMBEDDING                               PARAMS    ARCH          SIZE        DEVICE    
text-embedding-nomic-embed-text-v1.5              Nomic BERT    84.11 MB    Local     
```

## 2. Install Ollama & Enforce Loopback-Only Binding
Verified Homebrew at `/opt/homebrew/bin/brew`, installed Ollama, locked `OLLAMA_HOST` to `127.0.0.1:11434` via `launchctl` so no LAN devices can connect, and started the background service:

```bash
which brew
brew install ollama
launchctl setenv OLLAMA_HOST "127.0.0.1:11434"
brew services start ollama
```

### Verification Commands & Results
```bash
ollama --version
```
Output:
```text
ollama version is 0.40.21
```

```bash
lsof -nP -iTCP:11434 -sTCP:LISTEN
```
Output:
```text
COMMAND   PID         USER   FD   TYPE             DEVICE SIZE/OFF NODE NAME
ollama  91619 youruser    4u  IPv4 0x8247213e117d9b47      0t0  TCP 127.0.0.1:11434 (LISTEN)
```

```bash
curl -s http://127.0.0.1:11434
```
Output:
```text
Ollama is running
```

## 3. Baseline Local Chat Model (`qwen3:8b`)
Selected `qwen3:8b` (Apache 2.0 license, ~5.2 GB quantized weights - leaves ample RAM headroom on a 24 GB M4 Pro alongside macOS, FastAPI, Streamlit, and Qdrant).

```bash
ollama pull qwen3:8b
ollama list
```

Recorded output:
```text
NAME        ID              SIZE      MODIFIED      
qwen3:8b    500a1f067a9f    5.2 GB    3 minutes ago    
```

### Useful CLI Commands
- One-off question: `ollama run qwen3:8b "Your question here"`
- Interactive terminal chat: `ollama run qwen3:8b` (exit with `/bye`)
- Stop/restart background service: `brew services stop ollama` / `brew services restart ollama`
