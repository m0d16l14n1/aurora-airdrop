# Desktop AWDL end-to-end test bed: daemon + GTK app + a scripted peer over a veth pair
FROM debian:trixie
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libadwaita-1-0 dbus dbus-daemon \
      xvfb xauth x11-apps imagemagick iproute2 openssl procps adwaita-icon-theme librsvg2-common xdotool xfce4-panel xfconf dbus-x11 at-spi2-core fonts-cantarell fonts-noto-color-emoji \
      libgl1-mesa-dri ca-certificates sudo \
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 tester
