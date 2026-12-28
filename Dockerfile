# AI UI hub — python/hub.py serves Chat behind one Google login.
FROM python:3.12-slim

WORKDIR /app

# Dependency manifests first so code changes don't re-run pip install.
COPY python/chat/requirements.txt /tmp/requirements-chat.txt
RUN pip install --no-cache-dir -r /tmp/requirements-chat.txt

# Application code. config.json is gitignored, so no secrets land in the image —
# session_store.load_config() reads the environment instead (see cloudbuild.yaml).
COPY python/ ./python/
COPY VERSION ./

ENV PYTHONUNBUFFERED=1 \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    PORT=8080

EXPOSE 8080

# Shell form so ${PORT} expands — Cloud Run sets it.
CMD exec streamlit run python/hub.py \
      --server.port=${PORT} \
      --server.address=0.0.0.0
