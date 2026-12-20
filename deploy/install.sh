#!/usr/bin/env bash
# Install or upgrade Mas (idempotent) on Debian/Ubuntu, Fedora, RHEL/Rocky/AlmaLinux 9+, Amazon Linux 2023, Arch, openSUSE
# (systemd), Alpine (OpenRC; run `apk add bash` first), Gentoo (OpenRC or systemd), Devuan (sysvinit) or Void Linux
# (runit; run `xbps-install -S bash` first on a minimal image), Artix (runit, OpenRC or dinit) or Chimera (dinit;
# run `apk add bash` first), with nginx.
#
#   sudo ./deploy/install.sh                       # asks for the dashboard domain
#   sudo ./deploy/install.sh --domain mas.example.com --email you@example.com
#   sudo ./deploy/install.sh --no-nginx            # API on 127.0.0.1:7070 only (SSH tunnel)
#   sudo ./deploy/install.sh --admin syan          # name of the first account (asked otherwise)
#   sudo ./deploy/install.sh --admin syan --admin-password-file /root/pw   # no terminal (cloud-init, Ansible)
#
# Layout: /opt/mas/{src,venv}  /etc/mas/config.toml  /var/lib/mas/mas.db
set -euo pipefail
umask 022  # whatever the caller had: nothing root installs is writable by others

MAS_HOME=/opt/mas
SRC=$MAS_HOME/src
VENV=$MAS_HOME/venv
ETC=/etc/mas
DATA=/var/lib/mas
NGINX_CONF=/etc/nginx/sites-available/mas.conf   # Debian layout; set again below for the other distributions
NGINX_LINK=/etc/nginx/sites-enabled/mas.conf
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
STAMP=$(date +%Y%m%d%H%M%S)

DOMAIN=""
EMAIL=""
ADMIN=""
ADMIN_PASSWORD_FILE=""
WITH_NGINX=1

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN=${2:-}; shift 2 ;;
        --email) EMAIL=${2:-}; shift 2 ;;
        --admin) ADMIN=${2:-}; shift 2 ;;
        --admin-password-file) ADMIN_PASSWORD_FILE=${2:-}; shift 2 ;;
        --no-nginx) WITH_NGINX=0; shift ;;
        -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

# -- checks -------------------------------------------------------------------
if [ -n "$EMAIL" ] && ! [[ "$EMAIL" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]]; then
    die "invalid email: $EMAIL"
fi
if [ -n "$ADMIN_PASSWORD_FILE" ]; then
    [ -n "$ADMIN" ] || die "--admin-password-file needs --admin <name>"
    [ -f "$ADMIN_PASSWORD_FILE" ] && [ -r "$ADMIN_PASSWORD_FILE" ] || die "cannot read $ADMIN_PASSWORD_FILE"
fi
[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0"
[ -f "$REPO/pyproject.toml" ] && [ -d "$REPO/mas" ] || die "run this script from the Mas source tree"
if [ -d /run/systemd/system ]; then
    INIT=systemd
elif command -v openrc-run >/dev/null || [ -x /sbin/openrc-run ]; then
    INIT=openrc
elif [ "$(cat /proc/1/comm 2>/dev/null)" = dinit ] && command -v dinitctl >/dev/null; then
    INIT=dinit  # Artix, Chimera
elif { [ "$(cat /proc/1/comm 2>/dev/null)" = runit ] || [ -d /run/runit ]; } && command -v sv >/dev/null \
        && command -v chpst >/dev/null; then
    INIT=runit  # Void, Artix
    RUNIT_SERVICES=/var/service
    [ -d "$RUNIT_SERVICES" ] || RUNIT_SERVICES=/run/runit/service
elif [ "$(cat /proc/1/comm 2>/dev/null)" = init ] && [ -d /etc/init.d ] && command -v start-stop-daemon >/dev/null \
        && command -v update-rc.d >/dev/null && command -v service >/dev/null; then
    INIT=sysvinit  # Devuan
else
    die "Mas needs systemd, OpenRC, runit, dinit or sysvinit (WSL without systemd, s6… are not supported)"
fi
# Start, stop, reload and enable a service whatever the init system.
svc() {  # svc <verb> <service>
    if [ "$INIT" = systemd ]; then
        case "$1" in
            enable) systemctl enable --now --quiet "$2" ;;
            active) systemctl is-active --quiet "$2" ;;
            *) systemctl "$1" "$2" ;;
        esac
    elif [ "$INIT" = dinit ]; then
        # dinitctl waits for the service and what it depends on: never forever (a dependency that cannot start)
        case "$1" in
            enable) timeout 120 dinitctl --quiet enable "$2" >/dev/null 2>&1 || timeout 120 dinitctl --quiet start "$2" ;;
            active) dinitctl is-started "$2" >/dev/null 2>&1 ;;
            reload) dinitctl --quiet signal HUP "$2" ;;
            restart) dinitctl --quiet reload "$2" >/dev/null 2>&1; timeout 120 dinitctl --quiet restart "$2" ;;
            *) timeout 120 dinitctl --quiet "$1" "$2" ;;
        esac
    elif [ "$INIT" = runit ]; then
        # a service runs while its folder is linked where runsvdir looks; sv answers once runsv has started on it
        local d=/etc/sv/$2 i=0
        [ -d "$d" ] || d=/etc/runit/sv/$2
        case "$1" in
            enable) [ -d "$d" ] || return 1
                [ -e "$RUNIT_SERVICES/$2" ] || ln -s "$d" "$RUNIT_SERVICES/$2" ;;
            active) sv status "$RUNIT_SERVICES/$2" 2>/dev/null | grep -q '^run:'; return ;;
        esac
        while [ ! -e "$RUNIT_SERVICES/$2/supervise/ok" ] && [ "$i" -lt 50 ]; do sleep 0.2; i=$((i + 1)); done
        case "$1" in
            enable) sv start "$RUNIT_SERVICES/$2" >/dev/null 2>&1 ;;
            *) sv "$1" "$RUNIT_SERVICES/$2" >/dev/null ;;
        esac
    elif [ "$INIT" = sysvinit ]; then
        case "$1" in
            enable) update-rc.d "$2" defaults >/dev/null 2>&1 && update-rc.d "$2" enable >/dev/null 2>&1 \
                && service "$2" start >/dev/null 2>&1 ;;
            active) service "$2" status >/dev/null 2>&1 ;;
            *) service "$2" "$1" ;;
        esac
    else
        case "$1" in
            enable) rc-update add "$2" default >/dev/null && rc-service "$2" start >/dev/null 2>&1 ;;
            active) rc-service "$2" status >/dev/null 2>&1 ;;
            *) rc-service "$2" "$1" ;;
        esac
    fi
}

# -- distribution ---------------------------------------------------------------
# shellcheck disable=SC1091
. /etc/os-release
FAMILY=""
for id in $ID ${ID_LIKE:-}; do
    case "$id" in
        debian|ubuntu) FAMILY=debian; break ;;
        fedora|rhel|centos|rocky|almalinux|ol) FAMILY=rhel; break ;;
        arch|manjaro|endeavouros|artix|garuda) FAMILY=arch; break ;;
        opensuse*|suse|sles) FAMILY=suse; break ;;
        alpine) FAMILY=alpine; break ;;
        gentoo) FAMILY=gentoo; break ;;
        void) FAMILY=void; break ;;
        chimera) FAMILY=chimera; break ;;
    esac
done
[ -n "$FAMILY" ] || die "unsupported distribution: ${PRETTY_NAME:-$ID} (Debian/Ubuntu, Fedora, RHEL/Rocky/Alma, Amazon Linux, Arch, openSUSE, Alpine, Gentoo, Void or Chimera)"
log "Distribution: ${PRETTY_NAME:-$ID} ($FAMILY, $INIT)"
[ "$INIT" = systemd ] || warn "$INIT: every feature works, but apps (and Mas) run without systemd's sandbox \
(see 'mas platform')"

# -- packages -----------------------------------------------------------------
log "Installing system packages"
NEED=""
command -v npm >/dev/null || NEED="$NEED nodejs npm"
command -v nginx >/dev/null || NEED="$NEED nginx"
case "$FAMILY" in
    debian)
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        # shellcheck disable=SC2086
        if ! apt-get install -y -qq --no-install-recommends python3-venv git certbot python3-certbot-nginx $NEED >/dev/null; then
            # Without IPv6 (ipv6.disable=1, some VPS), the default site of Debian's nginx (listen [::]:80) stops
            # nginx from starting, and its package from installing: that line goes, the packages are set up again.
            [ ! -e /proc/net/if_inet6 ] && [ -f /etc/nginx/sites-available/default ] || die "apt-get install failed"
            warn "no IPv6 on this server: taking 'listen [::]:80' out of nginx's default site"
            sed -i '/^[[:space:]]*listen[[:space:]]*\[::\]:80/d' /etc/nginx/sites-available/default
            dpkg --configure -a >/dev/null
            # shellcheck disable=SC2086
            apt-get install -y -qq --no-install-recommends python3-venv git certbot python3-certbot-nginx $NEED \
                >/dev/null || die "apt-get install failed"
        fi
        # Ubuntu 22.04 has Python 3.10 by default, and 3.11 as a package of its own
        python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null \
            || apt-get install -y -qq --no-install-recommends python3.11 python3.11-venv >/dev/null \
            || apt-get install -y -qq --no-install-recommends python3.12 python3.12-venv >/dev/null || true ;;
    rhel)
        # certbot comes from EPEL on RHEL and its rebuilds; Fedora and Amazon Linux 2023 (no EPEL) have it
        if [ "$ID" != fedora ] && [ "$ID" != amzn ]; then
            dnf install -y -q epel-release >/dev/null 2>&1 || dnf install -y -q \
                "https://dl.fedoraproject.org/pub/epel/epel-release-latest-${VERSION_ID%%.*}.noarch.rpm" >/dev/null
        fi
        # shellcheck disable=SC2086
        dnf install -y -q git certbot python3-certbot-nginx tar findutils util-linux $NEED >/dev/null
        python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || dnf install -y -q python3.12 >/dev/null \
            || dnf install -y -q python3.11 >/dev/null ;;
    arch)
        # Artix (no systemd): the service definition of nginx and cron comes in a package per init system
        # (nginx-runit, cronie-openrc…), and cronie runs logrotate there (no logrotate.timer).
        ARTIX=""
        if [ "$INIT" = runit ] || [ "$INIT" = openrc ] || [ "$INIT" = dinit ]; then
            ARTIX="cronie cronie-$INIT"
            command -v nginx >/dev/null && [ -e /etc/runit/sv/nginx -o -e /etc/init.d/nginx -o -e /etc/dinit.d/nginx ] \
                || ARTIX="$ARTIX nginx-$INIT"
        fi
        # shellcheck disable=SC2086
        pacman -Sy --needed --noconfirm python git certbot certbot-nginx logrotate $NEED $ARTIX >/dev/null ;;
    suse)
        # shellcheck disable=SC2086
        zypper --non-interactive --quiet install -y python3 git certbot python3-certbot-nginx util-linux $NEED >/dev/null
        python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || zypper --non-interactive --quiet \
            install -y python312 >/dev/null || zypper --non-interactive --quiet install -y python311 >/dev/null ;;
    gentoo)
        # Binary packages from Gentoo's binhost where they fit (--getbinpkg), compiled otherwise. nginx gets the
        # realip module (Cloudflare and a proxy in front give the visitor's address with it): it is compiled then.
        # Node.js comes from nodejs.org below rather than a long compile of net-libs/nodejs.
        install -d /etc/portage/package.use
        printf '%s\n' "app-crypt/certbot certbot-nginx" "www-servers/nginx NGINX_MODULES_HTTP: realip" \
            > /etc/portage/package.use/mas
        GENTOO_PKGS="dev-vcs/git app-crypt/certbot sys-apps/iproute2 app-admin/logrotate net-misc/curl app-arch/xz-utils"
        command -v nginx >/dev/null || GENTOO_PKGS="$GENTOO_PKGS www-servers/nginx"
        # shellcheck disable=SC2086
        emerge --quiet --noreplace --getbinpkg $GENTOO_PKGS >/dev/null \
            || die "emerge failed: run it by hand to see why (emerge --ask $GENTOO_PKGS)" ;;
    void)
        # xbps updates itself first when the repository needs a newer one; nodejs brings npm, util-linux setpriv,
        # cronie runs logrotate every day.
        xbps-install -Suy xbps >/dev/null 2>&1 || true
        # only the missing ones: xbps-install calls a package already there an error
        VOID_PKGS=""
        for p in python3 git certbot certbot-nginx iproute2 procps-ng util-linux logrotate cronie curl tar ${NEED/npm/}; do
            xbps-query "$p" >/dev/null 2>&1 || VOID_PKGS="$VOID_PKGS $p"
        done
        # shellcheck disable=SC2086
        [ -z "$VOID_PKGS" ] || xbps-install -Sy $VOID_PKGS >/dev/null \
            || die "xbps-install failed: run it by hand to see why (xbps-install -S$VOID_PKGS)" ;;
    alpine)
        # iproute2 gives `ss` (Mas reads /proc/net without it), procps `pgrep`, tar a GNU tar for the copy below.
        # shellcheck disable=SC2086
        apk add --quiet --no-progress python3 git certbot certbot-nginx iproute2 procps tar shadow runuser setpriv logrotate $NEED >/dev/null ;;
    chimera)
        # apk 3 and a BSD userland: iproute2 gives `ss`, procps `pgrep`, util-linux-runuser `runuser` and `setpriv`,
        # shadow `useradd`, libarchive-progs `tar`, gsed the GNU sed this script uses, libgcc-chimera the libgcc_s that
        # the compiler of Next.js (SWC) needs. The service of nginx comes in a package of its own (nginx-dinit).
        # No logrotate here, so no cron for it either: Mas rotates the logs itself (mas.logrotation).
        CHIMERA_PKGS="python git certbot certbot-nginx iproute2 procps util-linux-runuser shadow libarchive-progs gsed libgcc-chimera curl"
        command -v npm >/dev/null || CHIMERA_PKGS="$CHIMERA_PKGS nodejs"
        command -v nginx >/dev/null || CHIMERA_PKGS="$CHIMERA_PKGS nginx nginx-dinit"
        # shellcheck disable=SC2086
        apk add --quiet --no-progress $CHIMERA_PKGS >/dev/null \
            || die "apk add failed: run it by hand to see why (apk add $CHIMERA_PKGS)" ;;
esac
# BSD sed (Chimera) takes `sed -i` differently: the GNU one where it is there under another name.
if ! sed --version >/dev/null 2>&1 && command -v gsed >/dev/null; then
    sed() { gsed "$@"; }
fi
# -- Node.js 20+ (the dashboard's Next.js and most apps need it) ----------------------------------------
# Node 20 at least: the dashboard's CSS (Tailwind's native module) needs it, and Node 18 is out of support.
# RHEL 9 and its rebuilds ship Node 16 by default, Amazon Linux 2023, Ubuntu 24.04 and Debian 12 Node 18, Ubuntu
# 22.04 Node 12: take a newer distribution package or stream when there is one, else the official build from
# nodejs.org (checked against its SHA-256 list) in /usr/local.
node_ok() {
    command -v node >/dev/null && node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 20 ? 0 : 1)' \
        2>/dev/null
}
if ! node_ok && [ "$ID" = amzn ]; then  # Amazon Linux 2023: nodejs22 / nodejs20 next to nodejs, chosen by alternatives
    for v in 22 20; do
        log "Node.js $(node -v 2>/dev/null || echo missing) is too old: installing nodejs$v"
        if dnf install -y -q "nodejs$v" "nodejs$v-npm" >/dev/null 2>&1 && alternatives --set node "/usr/bin/node-$v" \
                && hash -r && node_ok; then
            break
        fi
    done
fi
if ! node_ok && [ "$FAMILY" = rhel ] && dnf module list nodejs >/dev/null 2>&1; then
    for stream in 22 20; do
        log "Node.js $(node -v 2>/dev/null || echo missing) is too old: switching to the nodejs:$stream stream"
        dnf -y -q module reset nodejs >/dev/null 2>&1 || true
        if dnf -y -q module enable "nodejs:$stream" >/dev/null 2>&1 && dnf -y -q distro-sync nodejs npm >/dev/null 2>&1 \
                && node_ok; then
            break
        fi
    done
fi
if ! node_ok; then
    case "$(uname -m)" in
        x86_64) NODE_ARCH=x64 ;; aarch64|arm64) NODE_ARCH=arm64 ;; *) NODE_ARCH="" ;;
    esac
    [ -n "$NODE_ARCH" ] || die "Node.js 20+ is needed and none is packaged for $(uname -m): install it, then run this again"
    log "Node.js $(node -v 2>/dev/null || echo missing) is too old: installing the official Node.js 22 in /usr/local"
    case "$FAMILY" in
        debian) apt-get install -y -qq --no-install-recommends curl xz-utils ca-certificates >/dev/null ;;
        rhel) dnf install -y -q curl xz >/dev/null ;;
        suse) zypper --non-interactive --quiet install -y curl xz >/dev/null ;;
        arch) pacman -S --needed --noconfirm curl xz >/dev/null ;;
        gentoo|void) ;;  # installed above
        alpine) die "Node.js 20+ is needed: upgrade Alpine (the official build does not run on musl)" ;;
    esac
    NODE_TMP=$(mktemp -d)
    NODE_BASE=https://nodejs.org/dist/latest-v22.x
    curl -fsSL --proto '=https' "$NODE_BASE/SHASUMS256.txt" -o "$NODE_TMP/SHASUMS256.txt" \
        || die "could not reach nodejs.org to install Node.js"
    NODE_FILE=$(awk -v a="-linux-$NODE_ARCH.tar.xz" '$2 ~ a"$" {print $2; exit}' "$NODE_TMP/SHASUMS256.txt")
    [ -n "$NODE_FILE" ] || die "no Node.js build for linux-$NODE_ARCH on nodejs.org"
    curl -fsSL --proto '=https' "$NODE_BASE/$NODE_FILE" -o "$NODE_TMP/$NODE_FILE" || die "Node.js download failed"
    (cd "$NODE_TMP" && grep " $NODE_FILE\$" SHASUMS256.txt | sha256sum -c --quiet -) \
        || die "the Node.js download does not match its published SHA-256"
    tar -xJf "$NODE_TMP/$NODE_FILE" -C /usr/local --strip-components=1 --no-same-owner \
        --exclude='*/CHANGELOG.md' --exclude='*/LICENSE' --exclude='*/README.md'
    rm -rf "$NODE_TMP"
    hash -r
    node_ok || die "Node.js 20+ could not be installed"
fi

PYTHON=""
for candidate in python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        PYTHON=$(command -v "$candidate"); break
    fi
done
[ -n "$PYTHON" ] || die "Python 3.11+ required and none could be installed (found $(python3 -V 2>&1))"

# -- nginx layout -----------------------------------------------------------------
# Debian/Ubuntu: sites-available + sites-enabled. Elsewhere: conf.d, included from the http block of nginx.conf
# (Arch does not include it by default). Mas writes its sites the same way (mas.deploy.detect_layout).
if [ ! -d /etc/nginx/sites-enabled ]; then
    install -d -m 755 /etc/nginx/conf.d
    NGINX_CONF=/etc/nginx/conf.d/mas.conf
    NGINX_LINK=""
    # Alpine includes conf.d at the top level of nginx.conf (snippets outside http {}) and its sites from http.d:
    # those top-level snippets move to main.d, so conf.d can join the http block like everywhere else.
    if grep -Eq '^include[[:space:]]+/etc/nginx/conf\.d/\*\.conf;' /etc/nginx/nginx.conf; then
        log "Moving the top-level conf.d include of nginx.conf to /etc/nginx/main.d"
        cp /etc/nginx/nginx.conf "/etc/nginx/nginx.conf.mas-bak-$STAMP"
        install -d -m 755 /etc/nginx/main.d
        for f in /etc/nginx/conf.d/*.conf; do
            [ -e "$f" ] || continue
            case "$(basename "$f")" in mas*|00-mas*) ;; *) mv "$f" /etc/nginx/main.d/ ;; esac
        done
        sed -i 's|^include[[:space:]]\+/etc/nginx/conf\.d/\*\.conf;|include /etc/nginx/main.d/*.conf;|' /etc/nginx/nginx.conf
    fi
    if ! grep -Eq '^[[:space:]]*include[[:space:]]+(/etc/nginx/)?conf\.d/\*\.conf' /etc/nginx/nginx.conf; then
        log "Including /etc/nginx/conf.d/*.conf in nginx.conf"
        cp /etc/nginx/nginx.conf "/etc/nginx/nginx.conf.mas-bak-$STAMP"
        # awk, not sed '0,/re/': BusyBox sed (Alpine) does not know that GNU form.
        awk '{ print } !done && /^[[:space:]]*http[[:space:]]*\{/ { print "    include /etc/nginx/conf.d/*.conf;"; done = 1 }' \
            /etc/nginx/nginx.conf > /etc/nginx/nginx.conf.mas-new && cat /etc/nginx/nginx.conf.mas-new > /etc/nginx/nginx.conf
        rm -f /etc/nginx/nginx.conf.mas-new
    fi
fi
# No IPv6 on this server (ipv6.disable=1, some containers): the distribution's default server listens on [::]:80
# (Fedora, RHEL, Debian's default site), and nginx then refuses to start at all. Comment those lines out.
NGINX_TEST=$(nginx -t 2>&1 || true)   # pipefail: a failing nginx -t piped into grep would read as no match
# errno 97 (EAFNOSUPPORT) is spelled "Address family not supported" by glibc, "Unknown error" by Ubuntu's nginx
if [ ! -e /proc/net/if_inet6 ] && [[ "$NGINX_TEST" == *"Address family not supported"* \
        || "$NGINX_TEST" == *"[::]"*"failed (97:"* ]]; then
    for f in /etc/nginx/nginx.conf /etc/nginx/sites-enabled/* /etc/nginx/http.d/*.conf /etc/nginx/conf.d/*.conf; do
        [ -f "$f" ] && grep -Eq '^[[:space:]]*listen[[:space:]]+\[::\]' "$f" || continue
        f=$(readlink -f "$f")   # sites-enabled holds links: edit their target, keep the link
        log "No IPv6 here: commenting out the [::] listen lines of $f"
        # Backups outside the included folders: nginx would load a copy left in sites-enabled.
        install -d -m 700 /var/backups/mas-nginx
        cp "$f" "/var/backups/mas-nginx/$(basename "$f").$STAMP"
        sed -i 's/^\([[:space:]]*\)\(listen[[:space:]]\+\[::\]\)/\1# \2/' "$f"
    done
fi
svc enable nginx 2>/dev/null || true
# The logs of nginx (one per app) rotate with logrotate, which something must start every day: Arch leaves
# logrotate.timer off, Alpine runs it from crond's daily folder only when crond runs.
if [ "$INIT" = systemd ]; then
    if systemctl cat logrotate.timer >/dev/null 2>&1 && ! systemctl is-active --quiet logrotate.timer; then
        log "Turning on logrotate.timer (the logs of nginx are rotated every day)"
        systemctl enable --now --quiet logrotate.timer || warn "logrotate.timer could not be started"
    fi
elif [ "$INIT" = sysvinit ] && ! svc active cron; then
    # Devuan: cron runs logrotate and the daily apt job; minimal images come without it
    log "Starting cron (it runs logrotate and the security updates every day)"
    command -v cron >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cron >/dev/null \
        || warn "cron could not be installed"
    svc enable cron || warn "cron could not be started: the logs will not be rotated"
elif { [ "$INIT" = runit ] || { [ "$INIT" = dinit ] && [ "$FAMILY" = arch ]; } \
        || { [ "$INIT" = openrc ] && [ "$FAMILY" = arch ]; }; } && ! svc active cronie; then
    log "Starting cronie (it runs logrotate every day)"
    svc enable cronie || warn "cronie could not be started: the logs will not be rotated"
elif [ -x /etc/periodic/daily/logrotate ] && ! svc active crond; then
    log "Starting crond (it runs logrotate every day for the logs of nginx)"
    # Alpine: crond's service script comes with busybox-openrc, missing from minimal images
    [ -e /etc/init.d/crond ] || ! command -v apk >/dev/null || apk add --quiet --no-progress busybox-openrc >/dev/null
    svc enable crond || warn "crond could not be started: the logs of nginx will not be rotated"
fi
# Arch's logrotate comes with a systemd timer only: on Artix, cronie's daily folder runs it.
if [ "$INIT" != systemd ] && [ -d /etc/cron.daily ] && [ ! -e /etc/cron.daily/logrotate ] && command -v logrotate >/dev/null
then
    printf '#!/bin/sh\n# Written by Mas (install.sh): the daily rotation of the logs, run by cron.\nexec logrotate /etc/logrotate.conf\n' \
        > /etc/cron.daily/logrotate
    chmod 755 /etc/cron.daily/logrotate
fi

# SELinux (Fedora, RHEL…): nginx may then talk to the apps on 127.0.0.1 and serve the files under /srv/mas.
if command -v selinuxenabled >/dev/null && selinuxenabled; then
    log "SELinux: allowing nginx to reach the apps and read /srv/mas"
    setsebool -P httpd_can_network_connect 1 || warn "setsebool failed: nginx may not reach the apps"
    command -v semanage >/dev/null || ! command -v dnf >/dev/null \
        || dnf install -y -q policycoreutils-python-utils >/dev/null 2>&1 || true
    if command -v semanage >/dev/null; then
        semanage fcontext -a -t httpd_sys_content_t '/srv/mas(/.*)?' 2>/dev/null || true
        # the app's own folder: PHP sessions and its variables file, written by PHP-FPM (mas/selinux.py HOME_RULE)
        semanage fcontext -a -t httpd_sys_rw_content_t '/srv/mas/apps/[^/]+/\.home(/.*)?' 2>/dev/null || true
    else
        warn "semanage not found (dnf install policycoreutils-python-utils): Mas labels app folders at each deploy"
    fi
fi
# firewalld (Fedora, RHEL, openSUSE): open HTTP and HTTPS.
if command -v firewall-cmd >/dev/null && svc active firewalld; then
    firewall-cmd --quiet --permanent --add-service=http --add-service=https && firewall-cmd --quiet --reload || true
fi
# ufw (Ubuntu, when turned on): the same. Nothing is changed while ufw is off.
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
    log "ufw: allowing HTTP and HTTPS"
    ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null || warn "ufw allow failed: open ports 80 and 443"
fi

# -- source -------------------------------------------------------------------
if [ -f "$MAS_HOME/pyvenv.cfg" ]; then
    # Manual phase 1 install (venv directly in /opt/mas): replace it.
    log "Removing the previous manual install in $MAS_HOME"
    rm -rf "$MAS_HOME"
fi
install -d -m 755 "$MAS_HOME"

if [ "$REPO" != "$SRC" ]; then
    log "Copying source to $SRC"
    if [ -d "$SRC" ]; then
        mv "$SRC" "$SRC.mas-bak-$STAMP"
        # keep the 2 most recent backups
        ls -1d "$SRC".mas-bak-* 2>/dev/null | sort | awk '{ k[NR] = $0 } END { for (i = 1; i <= NR - 2; i++) print k[i] }' \
            | xargs -r rm -rf
    fi
    install -d -m 755 "$SRC"
    tar -C "$REPO" --exclude=./.venv --exclude=./web/node_modules --exclude=./web/.next \
        --exclude=./web/out --exclude='*.tar.gz' -cf - . | tar -C "$SRC" --no-same-owner -xf -
fi
# The code root runs belongs to root, whoever cloned it: a user who owned it could change what root runs next.
chown -R root:root "$SRC"
chmod -R go-w "$SRC"

log "Installing Python package in $VENV"
[ -x "$VENV/bin/python" ] || "$PYTHON" -I -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet --upgrade "$SRC"
ln -sf "$VENV/bin/mas" /usr/local/bin/mas

log "Building the dashboard"
# Built by the mas_build user in a copy of web/ (npm runs the install scripts of its packages), only out/ comes back.
"$VENV/bin/python" -I -m mas.selfupdate build-web "$SRC" >/dev/null  # -I: never the current folder's code

# -- config & data ------------------------------------------------------------
install -d -m 700 "$ETC" "$DATA"
install -d -m 755 /srv/mas
if command -v restorecon >/dev/null && command -v selinuxenabled >/dev/null && selinuxenabled; then
    restorecon -R /srv/mas 2>/dev/null || true
fi
if [ ! -f "$ETC/config.toml" ]; then
    log "Writing $ETC/config.toml"
    install -m 600 /dev/null "$ETC/config.toml"
    cat > "$ETC/config.toml" <<'EOF'
# Mas configuration. Restart after changes: systemctl restart mas (OpenRC: rc-service mas restart)

[server]
port = 7070
session_hours = 12
scan_interval = 60

[scan]
# Units to hide in addition to the built-in list (ssh, cron, nginx, systemd-*…)
extra_exclude_units = []
# Hide systemd units with no port and only system paths in their command
hide_os_daemons = true

[deploy]
# Apps deployed from GitHub: /srv/mas/apps/<app>, ports 7100-7999, 5 releases kept
keep_releases = 5
EOF
fi
if [ -n "$EMAIL" ] && ! grep -q '^letsencrypt_email' "$ETC/config.toml"; then
    if grep -q '^\[deploy\]' "$ETC/config.toml"; then
        sed -i "/^\[deploy\]/a letsencrypt_email = \"$EMAIL\"" "$ETC/config.toml"
    else
        printf '\n[deploy]\nletsencrypt_email = "%s"\n' "$EMAIL" >> "$ETC/config.toml"
    fi
fi

# -- admin account (before the service, so the dashboard is never open) ------
if [ -z "$(mas user list 2>/dev/null)" ]; then
    log "Creating the admin account"
    if [ -n "$ADMIN_PASSWORD_FILE" ]; then
        # first line of the file, through stdin: never on a command line or in the environment
        head -n 1 "$ADMIN_PASSWORD_FILE" | mas user create "${ADMIN,,}" --password-stdin \
            || die "the admin account could not be created (see above)"
        warn "delete $ADMIN_PASSWORD_FILE now, and turn on two-factor authentication: sudo mas user 2fa ${ADMIN,,}"
    fi
fi
if [ -z "$(mas user list 2>/dev/null)" ]; then
    [ -t 0 ] || die "no admin account yet: run 'sudo mas user create <name>' interactively, or this installer \
again with --admin <name> --admin-password-file <file>"
    while [ -z "$ADMIN" ]; do
        read -r -p "Admin username [admin]: " ADMIN
        ADMIN=${ADMIN:-admin}
        ADMIN=${ADMIN,,}
        if ! [[ "$ADMIN" =~ ^[a-z][a-z0-9_.-]{1,31}$ ]]; then
            warn "2-32 characters: lowercase letters, digits, . _ - (starting with a letter)"
            ADMIN=""
        fi
    done
    mas user create "$ADMIN"
fi

# -- service ------------------------------------------------------------------
if [ "$INIT" = systemd ]; then
    log "Installing mas.service"
    if [ -f /etc/systemd/system/mas.service ] && ! cmp -s "$SRC/deploy/mas.service" /etc/systemd/system/mas.service; then
        cp /etc/systemd/system/mas.service "/etc/systemd/system/mas.service.mas-bak-$STAMP"
    fi
    install -m 644 "$SRC/deploy/mas.service" /etc/systemd/system/mas.service
    systemctl daemon-reload
    systemctl enable --quiet mas
    systemctl restart mas
elif [ "$INIT" = dinit ]; then
    log "Installing /etc/dinit.d/mas (dinit)"
    install -d -m 700 /etc/mas/dinit
    for f in /etc/dinit.d/mas:mas.dinit /etc/mas/dinit/mas.run:mas.runit; do
        if [ -f "${f%%:*}" ] && ! cmp -s "$SRC/deploy/${f#*:}" "${f%%:*}"; then
            install -m 600 "${f%%:*}" "$ETC/${f#*:}.mas-bak-$STAMP"  # out of /etc/dinit.d: every file is a service
        fi
    done
    install -m 700 "$SRC/deploy/mas.runit" /etc/mas/dinit/mas.run
    install -m 644 "$SRC/deploy/mas.dinit" /etc/dinit.d/mas
    if [ -d /etc/logrotate.d ] && { [ ! -e /etc/logrotate.d/mas ] || grep -q '^# Written by Mas' /etc/logrotate.d/mas; }; then
        install -m 644 "$SRC/deploy/mas.logrotate" /etc/logrotate.d/mas
    fi
    if svc active mas; then svc restart mas; else svc enable mas || die "Mas could not be started"; fi
elif [ "$INIT" = runit ]; then
    log "Installing /etc/sv/mas (runit)"
    install -d -m 755 /etc/sv/mas
    if [ -f /etc/sv/mas/run ] && ! cmp -s "$SRC/deploy/mas.runit" /etc/sv/mas/run; then
        install -m 600 /etc/sv/mas/run "$ETC/mas.runit.mas-bak-$STAMP"
    fi
    install -m 755 "$SRC/deploy/mas.runit" /etc/sv/mas/run
    if [ -d /etc/logrotate.d ] && { [ ! -e /etc/logrotate.d/mas ] || grep -q '^# Written by Mas' /etc/logrotate.d/mas; }; then
        install -m 644 "$SRC/deploy/mas.logrotate" /etc/logrotate.d/mas
    fi
    if svc active mas; then svc restart mas; else svc enable mas || die "Mas could not be started"; fi
elif [ "$INIT" = sysvinit ]; then
    log "Installing /etc/init.d/mas (sysvinit)"
    if [ -f /etc/init.d/mas ] && ! cmp -s "$SRC/deploy/mas.sysv" /etc/init.d/mas; then
        install -m 644 /etc/init.d/mas "$ETC/mas.sysv.mas-bak-$STAMP"  # out of /etc/init.d: every file is a service
    fi
    install -m 755 "$SRC/deploy/mas.sysv" /etc/init.d/mas
    if [ -d /etc/logrotate.d ] && { [ ! -e /etc/logrotate.d/mas ] || grep -q '^# Written by Mas' /etc/logrotate.d/mas; }; then
        install -m 644 "$SRC/deploy/mas.logrotate" /etc/logrotate.d/mas
    fi
    update-rc.d mas defaults >/dev/null 2>&1
    update-rc.d mas enable >/dev/null 2>&1
    service mas restart >/dev/null 2>&1 || service mas start
else
    log "Installing /etc/init.d/mas (OpenRC)"
    if [ -f /etc/init.d/mas ] && ! cmp -s "$SRC/deploy/mas.openrc" /etc/init.d/mas; then
        # kept out of /etc/init.d, where every file is a service
        install -m 644 /etc/init.d/mas "$ETC/mas.openrc.mas-bak-$STAMP"
    fi
    for old in /etc/init.d/mas.mas-bak-*; do  # left there by earlier installers
        if [ -e "$old" ]; then
            mv "$old" "$ETC/mas.openrc.${old#/etc/init.d/mas.}"
            chmod 644 "$ETC/mas.openrc.${old#/etc/init.d/mas.}"
        fi
    done
    install -m 755 "$SRC/deploy/mas.openrc" /etc/init.d/mas
    # Rotation of /var/log/mas.log and the apps' logs (OpenRC has no journal); yours stays if you edited it.
    if [ -d /etc/logrotate.d ] && { [ ! -e /etc/logrotate.d/mas ] || grep -q '^# Written by Mas' /etc/logrotate.d/mas; }; then
        install -m 644 "$SRC/deploy/mas.logrotate" /etc/logrotate.d/mas
    fi
    rc-update add mas default >/dev/null
    rc-service mas restart >/dev/null 2>&1 || rc-service mas start
fi

# -- nginx + certificate ------------------------------------------------------
if [ "$WITH_NGINX" -eq 1 ]; then
    if [ -z "$DOMAIN" ] && [ -t 0 ]; then
        read -r -p "Dashboard domain (e.g. mas.example.com, empty to skip): " DOMAIN
    fi
fi

if [ "$WITH_NGINX" -eq 1 ] && [ -n "$DOMAIN" ]; then
    [[ "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || die "invalid domain: $DOMAIN"

    if [ ! -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
        log "Requesting a certificate for $DOMAIN (DNS must point to this server)"
        if [ -z "$EMAIL" ] && [ -t 0 ]; then
            read -r -p "Email for Let's Encrypt expiry notices (empty = none): " EMAIL
        fi
        if [ -n "$EMAIL" ]; then CONTACT=(-m "$EMAIL"); else CONTACT=(--register-unsafely-without-email); fi
        # certbot.timer may be renewing other certificates right now: wait for it.
        for _ in $(seq 1 60); do
            pgrep -x certbot >/dev/null || break
            [ "$_" -eq 1 ] && log "Another certbot is running (renewal?), waiting for it to finish"
            sleep 5
        done
        certbot certonly --nginx --non-interactive --agree-tos "${CONTACT[@]}" \
            --cert-name "$DOMAIN" -d "$DOMAIN" \
            || die "certbot failed (see its message above). Mas is installed; fix the cause, then re-run this script"
    fi

    log "Installing nginx vhost $NGINX_CONF"
    BACKUP=""
    if [ -f "$NGINX_CONF" ]; then
        BACKUP="$NGINX_CONF.mas-bak-$STAMP"
        cp "$NGINX_CONF" "$BACKUP"
    fi
    sed "s/__DOMAIN__/$DOMAIN/g" "$SRC/deploy/nginx-mas.conf" > "$NGINX_CONF.tmp"
    # No IPv6 on this server (ipv6.disable=1): a [::] listen would make nginx refuse the whole configuration.
    [ -e /proc/net/if_inet6 ] || sed -i '/listen \[::\]/d' "$NGINX_CONF.tmp"
    # nginx 1.25.1 and later: "listen ... http2" is deprecated (a warning at every nginx -t), "http2 on;" replaces it.
    NGINX_V=$(nginx -v 2>&1 | sed -n 's#.*nginx/\([0-9][0-9.]*\).*#\1#p')
    if [ -n "$NGINX_V" ] && [ "$(printf '%s\n1.25.1\n' "$NGINX_V" | sort -V | head -n1)" = "1.25.1" ]; then
        sed -i -e 's/^\(\s*\)listen 443 ssl http2;$/\1listen 443 ssl;\n\1http2 on;/' \
            -e 's/^\(\s*\)listen \[::\]:443 ssl http2;$/\1listen [::]:443 ssl;/' "$NGINX_CONF.tmp"
    fi
    mv "$NGINX_CONF.tmp" "$NGINX_CONF"
    [ -z "$NGINX_LINK" ] || ln -sf "$NGINX_CONF" "$NGINX_LINK"

    NGINX_TEST_LOG=$(mktemp)
    if ! nginx -t 2>"$NGINX_TEST_LOG"; then
        cat "$NGINX_TEST_LOG" >&2
        if [ -n "$BACKUP" ]; then mv "$BACKUP" "$NGINX_CONF"; else rm -f "$NGINX_CONF" ${NGINX_LINK:+"$NGINX_LINK"}; fi
        die "nginx -t failed, previous configuration restored, nginx NOT reloaded"
    fi
    rm -f "$NGINX_TEST_LOG"
    svc reload nginx
    URL="https://$DOMAIN"
else
    URL=""
fi

# -- done ---------------------------------------------------------------------
sleep 1
if [ "$INIT" = systemd ]; then
    svc active mas || warn "mas.service is not running: journalctl -u mas -n 50"
else
    svc active mas || warn "mas is not running: tail -n 50 /var/log/mas.log"
fi
mas --version 2>/dev/null || true
log "Mas is installed"
if [ -n "$URL" ]; then
    echo "    Dashboard: $URL"
else
    echo "    Dashboard (no domain): from your PC run"
    echo "      ssh -L 7070:127.0.0.1:7070 $(logname 2>/dev/null || echo user)@$( (hostname -I 2>/dev/null || hostname -i 2>/dev/null || uname -n) | awk '{print $1}')"
    echo "    then open http://localhost:7070"
fi
echo "    CLI: mas --help   (mas scan, mas logs <service>, mas restart <service>, mas history…)"
