# syntax=docker/dockerfile:1
# Pure-Kamailio SIP proxy for Cisco CUCM Built-in Bridge (BIB) recording trunks.
#   docker build -t kamailio-cisco-bib-proxy .
FROM debian:bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends kamailio netbase python3 \
 && rm -rf /var/lib/apt/lists/*
COPY kamailio.cfg start.sh fork_agent.py /opt/bib-proxy/
RUN sed -i 's/\r$//' /opt/bib-proxy/kamailio.cfg /opt/bib-proxy/start.sh \
    /opt/bib-proxy/fork_agent.py \
 && chmod 755 /opt/bib-proxy/start.sh /opt/bib-proxy/fork_agent.py
EXPOSE 5060
ENTRYPOINT ["/opt/bib-proxy/start.sh"]
