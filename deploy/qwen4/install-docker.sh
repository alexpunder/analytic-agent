#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
    printf 'Запустите установку с sudo.\n' >&2
    exit 1
fi

source /etc/os-release
if [[ "$ID" != ubuntu || "$(dpkg --print-architecture)" != amd64 || ! -d /run/systemd/system ]]; then
    printf 'Поддерживается Ubuntu amd64 с systemd. Обнаружено: %s.\n' "$PRETTY_NAME" >&2
    exit 1
fi
if ! command -v nvidia-smi >/dev/null || ! nvidia-smi -L; then
    printf 'NVIDIA GPU недоступна на хосте. Выберите образ Ubuntu GPU или установите драйвер и проверьте nvidia-smi -L.\n' >&2
    exit 1
fi

unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock
export DEBIAN_FRONTEND=noninteractive

apt_updated=0
install_packages() {
    if (( ! apt_updated )); then
        apt-get update
        apt_updated=1
    fi
    apt-get install -y --no-install-recommends "$@"
}

if ! command -v curl >/dev/null || ! command -v python3 >/dev/null || ! command -v ss >/dev/null; then
    install_packages ca-certificates curl python3 iproute2
fi

if ! command -v docker >/dev/null; then
    install -d -m 0755 /etc/apt/keyrings
    curl --fail --silent --show-error --retry 3 \
        https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod 0644 /etc/apt/keyrings/docker.asc
    cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    apt_updated=0
    install_packages docker-ce docker-ce-cli containerd.io docker-compose-plugin
elif ! docker compose version >/dev/null 2>&1; then
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' docker.io 2>/dev/null || true)" == installed ]]; then
        install_packages docker-compose-v2
    else
        install_packages docker-compose-plugin
    fi
fi

systemctl enable --now docker
docker compose version

if [[ "$(docker info --format '{{if index .Runtimes "nvidia"}}yes{{end}}')" != yes ]]; then
    running_containers=$(docker ps --quiet)
    if [[ -n "$running_containers" ]]; then
        printf 'Настройка NVIDIA требует перезапуска Docker. Сначала остановите другие контейнеры в удобное время.\n' >&2
        exit 1
    fi
    if ! command -v nvidia-ctk >/dev/null; then
        if ! command -v gpg >/dev/null; then
            install_packages gpg
        fi
        install -d -m 0755 /etc/apt/keyrings
        curl --fail --silent --show-error --retry 3 \
            https://nvidia.github.io/libnvidia-container/gpgkey \
            | gpg --dearmor > /etc/apt/keyrings/nvidia-container-toolkit.gpg
        chmod 0644 /etc/apt/keyrings/nvidia-container-toolkit.gpg
        curl --fail --silent --show-error --retry 3 \
            https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
            | sed 's#^deb https://#deb [signed-by=/etc/apt/keyrings/nvidia-container-toolkit.gpg] https://#' \
            > /etc/apt/sources.list.d/nvidia-container-toolkit.list
        apt_updated=0
        install_packages nvidia-container-toolkit
    fi
    nvidia-ctk runtime configure --runtime=docker
    systemctl restart docker
fi

if [[ "$(docker info --format '{{if index .Runtimes "nvidia"}}yes{{end}}')" != yes ]]; then
    printf 'Docker не зарегистрировал NVIDIA runtime.\n' >&2
    exit 1
fi
