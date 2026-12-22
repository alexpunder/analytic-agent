#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
    printf 'Запустите sudo bash deploy.sh на сервере.\n' >&2
    exit 1
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
deploy_dir=/opt/analytic-agent-qwen4
repo=https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF
revision=3260a77d6f04ad2a5b227b1915b6a1d148140fad
shard1=Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf
shard2=Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf

unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock
install -d -m 0755 "$deploy_dir" "$deploy_dir/models"
exec 9>"$deploy_dir/deploy.lock"
if ! flock -n 9; then
    printf 'Развёртывание Qwen4 уже выполняется.\n' >&2
    exit 1
fi

bash "$script_dir/install-docker.sh"
if [[ "$script_dir" != "$deploy_dir" ]]; then
    install -m 0644 "$script_dir/compose.yaml" "$deploy_dir/compose.yaml"
fi
compose=(docker compose --project-directory "$deploy_dir" -f "$deploy_dir/compose.yaml")
"${compose[@]}" config --quiet
image=$("${compose[@]}" config --images)

if [[ -z "$("${compose[@]}" ps --status running --quiet model)" ]] &&
   [[ -n "$(ss -H -ltn 'sport = :8080')" ]]; then
    printf 'Порт 8080 уже занят. Освободите его перед развёртыванием.\n' >&2
    exit 1
fi

download_shard() {
    local file=$1 expected_size=$2 digest=$3 target part
    target="$deploy_dir/models/$file"
    part="$target.part"
    if [[ -f "$target" ]]; then
        printf '%s  %s\n' "$digest" "$target" | sha256sum --check
        return
    fi
    if [[ ! -f "$part" || "$(stat -c '%s' "$part")" != "$expected_size" ]]; then
        printf 'Загрузка %s\n' "$file"
        curl --fail --silent --show-error --location --retry 4 --retry-delay 4 \
            --connect-timeout 15 --speed-limit 1024 --speed-time 45 --continue-at - \
            "$repo/resolve/$revision/UD-IQ4_XS/$file?download=true" -o "$part"
    fi
    if ! printf '%s  %s\n' "$digest" "$part" | sha256sum --check; then
        mv -- "$part" "$part.invalid.$(date +%s)"
        printf 'Контрольная сумма %s не совпала. Повторите запуск для загрузки файла заново.\n' "$file" >&2
        return 1
    fi
    mv -- "$part" "$target"
}

pids=()
if ! docker image inspect "$image" >/dev/null 2>&1; then
    "${compose[@]}" pull model &
    pids+=("$!")
fi
download_shard "$shard1" 20516282464 9ac1d6d207656af457571f7acd06896f0af1a71c40cd14ea1c99d2c1d2bd1832 &
pids+=("$!")
download_shard "$shard2" 11520258240 419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4 &
pids+=("$!")
failed=0
for pid in "${pids[@]}"; do
    wait "$pid" || failed=1
done
if (( failed )); then
    exit 1
fi

if ! "${compose[@]}" up -d --pull never --wait --wait-timeout 300 model; then
    "${compose[@]}" logs --tail 40 model
    exit 1
fi

python3 - <<'PY'
import json
import urllib.request

base = "http://127.0.0.1:8080"
alias = "qwen4-35b-a3b"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def request(path, data=None):
    payload = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(base + path, data=payload, headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=120) as response:
        return json.load(response)

if request("/health").get("status") != "ok":
    raise SystemExit("llama.cpp не подтвердил готовность через /health.")
if alias not in {model["id"] for model in request("/v1/models")["data"]}:
    raise SystemExit("API не вернул ожидаемое имя модели.")
props = request("/props")
if props.get("total_slots") != 1 or props.get("default_generation_settings", {}).get("n_ctx") != 16384:
    raise SystemExit("Сервер запущен с неожиданным контекстом или числом слотов.")
result = request("/v1/chat/completions", {
    "model": alias,
    "messages": [{"role": "user", "content": "Reply with the single word READY."}],
    "temperature": 0.0,
    "reasoning_effort": "low",
    "max_tokens": 512,
})
content = result["choices"][0]["message"].get("content") or ""
if content.strip().rstrip(".") != "READY":
    raise SystemExit("API ответил, но проверочный ответ отличается от READY.")
print(f"Qwen4 готова. API: {base}/v1, модель: {alias}, контекст: 16384, слотов: 1.")
PY
