# The world image: the official agent-server with the world terminal baked in.
#
# Every new sandbox starts from this image, so the terminal is created inside
# the world before the agent runs its first command. Nothing here changes the
# sandbox size, the ports, or the agent-server: the official image is the base.
FROM ghcr.io/openhands/agent-server:1.63.1-python

USER root

# iproute2 provides `tc`, the shaper behind the declared 20 GB/s NIC.
RUN apt-get update \
 && apt-get install -y --no-install-recommends iproute2 sudo \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /opt/vlinux

COPY vlinux.py /opt/vlinux/vlinux.py
COPY entrypoint.sh /opt/vlinux/entrypoint.sh

RUN chmod 0755 /opt/vlinux/entrypoint.sh /opt/vlinux/vlinux.py

# Non-interactive bash sources the hook; the hook re-executes inside the world.
ENV BASH_ENV=/etc/vlinux/hook.sh
# World state lives outside the agent home so the home itself can be bound in.
ENV VLINUX_HOME=/var/lib/vlinux

# The platform passes the agent-server command; we provision, then exec it.
ENTRYPOINT ["/opt/vlinux/entrypoint.sh"]
