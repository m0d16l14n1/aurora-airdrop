# The service under its real systemd unit, with polkitd and logind: for tests/e2e/systemd/run.sh
FROM aurora-awdl-e2e
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      systemd systemd-sysv polkitd libpam-systemd curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1001 other
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
