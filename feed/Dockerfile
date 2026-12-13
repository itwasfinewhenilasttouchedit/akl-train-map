FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get -y upgrade && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check && \
    python -m pip uninstall -y pip && rm -rf /usr/local/lib/python3.13/ensurepip
COPY feed.py live.py alerts.py archive.py ./
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app
CMD ["uvicorn","feed:app","--host","0.0.0.0","--port","8080"]
