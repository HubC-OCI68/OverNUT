FROM python:3.13-slim

RUN groupadd -g 10001 overnut && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin overnut \
 && install -d -o 10001 -g 10001 -m 0700 /data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY overnut overnut

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
EXPOSE 8443
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["python", "-c", "import ssl, urllib.request as u; u.urlopen('https://127.0.0.1:8443/healthz', context=ssl._create_unverified_context(), timeout=4)"]
CMD ["python", "-m", "overnut"]
