# Asterisk 20 with chan_quectel, for the USB GSM modem phone line.
# Built by `docker compose --profile asterisk up -d --build`; everything in it is
# free and open source. The OpenCall config files are mounted at /opt/opencall and
# copied into /etc/asterisk at start, with the passwords from .env filled in.
FROM ubuntu:24.04

# chan_quectel at a fixed commit, so a rebuild gets the same driver.
ARG QUECTEL_REPO=https://github.com/IchthysMaranatha/asterisk-chan-quectel.git
ARG QUECTEL_REF=3d45c7f072131296a7e3c1a4faf5bb18751dbd87

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      asterisk asterisk-modules libasound2t64 libsqlite3-0 ca-certificates \
      asterisk-dev build-essential autoconf automake git libsqlite3-dev libasound2-dev \
 && git clone "$QUECTEL_REPO" /src/quectel \
 && cd /src/quectel && git checkout "$QUECTEL_REF" \
 && ./bootstrap \
 && ./configure --with-astversion=20.6 DESTDIR=/usr/lib/x86_64-linux-gnu/asterisk/modules \
 && make && make install \
 && cd / && rm -rf /src \
 && apt-get purge -y asterisk-dev build-essential autoconf automake git libsqlite3-dev libasound2-dev \
 && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/opencall-asterisk
RUN chmod +x /usr/local/bin/opencall-asterisk
ENTRYPOINT ["/usr/local/bin/opencall-asterisk"]
