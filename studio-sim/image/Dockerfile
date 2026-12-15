# csstudio: ONE image shared by every machine in the studio sim.
#   artist + super -> start the browser desktop (webtop's own /init)
#   farm           -> compose overrides the entrypoint with csstudio-farm
# Base: LinuxServer webtop (Ubuntu 24.04, XFCE, Selkies streaming, arm64 + amd64).
FROM lscr.io/linuxserver/webtop:ubuntu-xfce

# Corporate TLS proxy: trust the CA bundle BEFORE any download.
# Copy ~/.config/csstudio/ca-bundle.pem to image/certs/csstudio-ca.crt first (see README).
COPY image/certs/ /usr/local/share/ca-certificates/csstudio/
RUN update-ca-certificates || true
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ffmpeg git curl ca-certificates zenity libnotify-bin \
 && rm -rf /var/lib/apt/lists/*

# webtop:ubuntu-xfce is now Ubuntu 26.04 (Python 3.14, no torch 2.7 wheels), so the venv
# uses a standalone Python 3.12 installed by uv (native TLS so the corporate CA is trusted).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_NATIVE_TLS=1 \
    UV_PYTHON_INSTALL_DIR=/opt/csstudio/python \
    UV_LINK_MODE=copy

# Python stack for Griptape + OB TOOLING (CPU PyTorch).
COPY image/requirements.txt /opt/csstudio/requirements.txt
RUN uv python install 3.12 \
 && uv venv --python 3.12 --seed /opt/csstudio/venv \
 && VIRTUAL_ENV=/opt/csstudio/venv uv pip install --no-cache \
      --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match \
      -r /opt/csstudio/requirements.txt \
 && chmod -R a+rX /opt/csstudio

ENV PATH=/opt/csstudio/venv/bin:/opt/csstudio/bin:$PATH \
    GTN_PYTHON=/opt/csstudio/venv/bin/python \
    FARM_ROOT=/mnt/studio/_farm \
    STUDIO_ROOT=/mnt/studio \
    OB_TOOLS=/opt/ob-tools

# Griptape Nodes desktop app: official Linux ARM64 AppImage, extracted (no FUSE in containers).
ARG GTN_DESKTOP_URL=https://griptape-nodes-desktop-releases-1.s3.us-west-2.amazonaws.com/stable/ai.griptape.nodes.desktop-linux-arm64-stable.AppImage
RUN cd /tmp && curl -fsSL -o gtn.AppImage "$GTN_DESKTOP_URL" && chmod +x gtn.AppImage \
 && ./gtn.AppImage --appimage-extract >/dev/null && mv squashfs-root /opt/griptape-nodes-desktop \
 && rm gtn.AppImage && chmod -R a+rX /opt/griptape-nodes-desktop \
 && install -Dm644 /opt/griptape-nodes-desktop/ai.griptape.nodes.desktop.png \
      /usr/share/pixmaps/ai.griptape.nodes.desktop.png
COPY farmq/farmq.py /opt/csstudio/farmq/farmq.py
COPY image/bin/ /opt/csstudio/bin/
# Griptape library set matched to Oliver's Mac (read by csstudio-libraries).
COPY image/share/gtn-libraries.json /opt/csstudio/share/gtn-libraries.json
# Dashboard service for the supervisor desktop (webtop runs /custom-services.d).
COPY image/services/ /custom-services.d/
# Applications menu entries (artist + super): desktop app, plus the older browser launcher.
COPY image/share/griptape-nodes.desktop image/share/griptape-nodes-desktop.desktop \
     image/share/csstudio-send-to-farm.desktop /usr/share/applications/
# Thunar "Send to farm" right-click action for *.py (desktops run /custom-cont-init.d at start).
COPY image/cont-init/ /custom-cont-init.d/
# Repo files are mode 600 on the Mac: make them readable + executable for uid 1000.
RUN chmod 644 /usr/share/applications/griptape-nodes*.desktop /usr/share/applications/csstudio-send-to-farm.desktop \
 && chmod 755 /custom-cont-init.d/* \
 && chmod 644 /opt/csstudio/share/gtn-libraries.json \
 && chmod 755 /opt/csstudio/bin/* /custom-services.d/* /opt/csstudio/farmq/farmq.py \
 && chmod 755 /opt/csstudio/farmq \
 && ln -sf /opt/csstudio/farmq/farmq.py /opt/csstudio/bin/farmq \
 && chmod +x /opt/csstudio/farmq/farmq.py

LABEL org.opencontainers.image.title="csstudio" \
      org.opencontainers.image.description="CS Studio sim machine image (artist, supervisor, farm)"
