FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -m payflow && mkdir -p /data && chown payflow /data
USER payflow
ENV HOST=0.0.0.0 PORT=8000 PAYFLOW_DB=/data/payflow.db
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/api/health')"
CMD ["python", "app.py"]
