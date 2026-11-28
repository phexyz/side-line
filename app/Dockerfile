# Build from the REPO ROOT (the image needs model/ and one recorded game for replay):
#   docker build -f app/Dockerfile -t courtside-relay .
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    MODE=paper HOST=0.0.0.0 PORT=8000 LOG_DIR=/srv/logs DATA_DIR=/srv/data
WORKDIR /srv

COPY app/requirements.txt app/requirements.txt
RUN pip install --no-cache-dir -r app/requirements.txt

COPY model/fair_value.py model/params.json model/
COPY app/ app/
# one recorded game so MODE=replay works inside the container (rehearsal)
COPY data/lal-sas-2026-11-27/kalshi_trades.json data/lal-sas-2026-11-27/espn.json data/lal-sas-2026-11-27/

RUN useradd --system --uid 10001 relay && mkdir -p /srv/logs && chown relay /srv/logs
USER relay
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/api/health')"
CMD ["python", "-m", "app.server.main"]
