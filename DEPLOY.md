# Развёртывание Qwen4 через llama.cpp

Комплект рассчитан на свежую **Ubuntu amd64 с systemd** и установленным
драйвером NVIDIA. На сервере должна работать команда `nvidia-smi -L`.
Для нового инстанса подходит образ **Ubuntu GPU**. CUDA-библиотеки для
llama.cpp приходят с контейнером, а скрипт настраивает доступ контейнера
к GPU через NVIDIA Container Toolkit. Комплект предназначен для GPU-VM
или выделенного сервера с Docker на хосте. Обычный RunPod Pod уже
является контейнером. Для него нужен шаблон с CUDA-образом llama.cpp и
постоянным томом. [Docker Engine](https://docs.docker.com/engine/install/ubuntu/) ·
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)

## Установка одной командой

Скопируйте на сервер папку [deploy/qwen4](deploy/qwen4) целиком. Из корня
репозитория на своей машине это можно сделать так, подставив логин и адрес:

```powershell
scp -r deploy/qwen4 user@server:~/
```

На сервере выполните одну команду:

```bash
sudo bash ~/qwen4/deploy.sh
```

Если на сервере уже есть checkout репозитория, из его корня достаточно
`sudo bash deploy/qwen4/deploy.sh`.

- [install-docker.sh](deploy/qwen4/install-docker.sh) проверяет драйвер,
  устанавливает отсутствующие Docker Engine и Compose и настраивает NVIDIA
  runtime. Если настройка runtime требует перезапуска Docker с работающими
  контейнерами, скрипт останавливается с сообщением.
- [deploy.sh](deploy/qwen4/deploy.sh) загружает закреплённый образ и два
  файла GGUF, сверяет SHA-256, запускает Compose и проверяет `/health`,
  имя модели, контекст и один синтетический текстовый ответ.
- [compose.yaml](deploy/qwen4/compose.yaml) задаёт одну GPU, один слот,
  контекст 16 384, thinking, Jinja для вызова инструментов и чтение
  engram с диска. Образ llama.cpp закреплён по digest.

Файлы модели и рабочий Compose сохраняются в
`/opt/analytic-agent-qwen4`. Веса занимают около 32 ГБ. На диске также
понадобится место под CUDA-образ. Квантизация **UD-IQ4_XS**, оба GGUF из
закреплённой версии репозитория Unsloth. На предыдущей A5000 сборка с этими
весами заработала с 24 ГБ VRAM. [Файлы модели](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/3260a77d6f04ad2a5b227b1915b6a1d148140fad/UD-IQ4_XS)

После обрыва загрузки запустите ту же команду. Загрузка продолжится с файлов
`.part`, а скачанные файлы будут проверены по контрольным суммам. Скрипт
завершается успешно после ответа модели. Сообщение о готовности содержит
адрес API и имя модели.

## Адрес и подключение

На сервере API слушает **`http://127.0.0.1:8080/v1`**, имя модели —
**`qwen4-35b-a3b`**. После обновления `SERVER_ADDRESS`, `SERVER_LOGIN`
и `SERVER_PASSWORD` в локальном `.env` достаточно сообщить, что установка
завершилась. Адрес SSH берётся из `.env`, порт API определяется по Compose
и проверяется через `/health` и `/v1/models`. Передавать адрес модели
или пароль в чате не требуется.

Для ручного доступа через OpenSSH используйте отдельное окно терминала:

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18081:127.0.0.1:8080 user@server
```

Параметры клиента при открытом туннеле:

```dotenv
LLM_BASE_URL=http://127.0.0.1:18081/v1
LLM_MODEL=qwen4-35b-a3b
```

Для серверов вне РФ используйте синтетические сценарии.

## Управление на сервере

```bash
cd /opt/analytic-agent-qwen4
sudo docker compose ps
sudo docker compose logs --tail 80 model
sudo docker compose stop model
sudo docker compose up -d --wait model
```

`stop model` освобождает память GPU внутри VM. Оплата аренды VM зависит
от правил провайдера и состояния сервера в его панели.
