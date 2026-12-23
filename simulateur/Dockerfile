# Faux onduleur : agent SNMPv3 qui sert la MIB RFC 1628. Réservé aux essais.
FROM ubuntu:24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends snmpd python3 \
 && rm -rf /var/lib/apt/lists/*
COPY snmpd.conf /etc/snmp/snmpd.conf
COPY agent.py /usr/local/bin/ups-sim
RUN chmod 755 /usr/local/bin/ups-sim
EXPOSE 161/udp
CMD ["snmpd", "-f", "-Lo", "-C", "-c", "/etc/snmp/snmpd.conf", "udp:161"]
