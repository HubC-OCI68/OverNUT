FROM ubuntu:24.04

RUN apt-get update \
 && apt-get install -y --no-install-recommends nut-server nut-client nut-snmp python3-minimal \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 10001 overnut && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin overnut

COPY supervisor.py /usr/local/bin/supervisor.py

ENV NUT_CONFPATH=/etc/overnut-nut \
    NUT_STATEPATH=/run/nut \
    NUT_ALTPIDPATH=/run/nut \
    NUT_QUIET_INIT_UPSNOTIFY=true \
    PYTHONUNBUFFERED=1

USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["upsc", "-l", "127.0.0.1"]
ENTRYPOINT ["python3", "/usr/local/bin/supervisor.py"]
