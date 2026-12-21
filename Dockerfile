FROM node:24-bookworm-slim AS node_runtime

FROM python:3.12.14-slim

# Устанавливаем mc и библиотеки для Node.js.
RUN apt-get update \
    && apt-get install -y libatomic1 libstdc++6 mc \
    && rm -rf /var/lib/apt/lists/*

# Node.js нужен API для вычисления формул с ограниченными разрешениями.
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
RUN node --permission --version

# Установите переменную TZ для указания часового пояса Москвы
ENV TZ=Europe/Moscow

# Создаём рабочую папку
RUN mkdir /state_ui

# Делаем её текущей
WORKDIR /state_ui

# Копируем зависимости
COPY state_ui/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

# Копируем все файлы проекта в /state_ui
COPY state_ui/ /state_ui/

# Порты Panel и API
ENV API_HOST=0.0.0.0
EXPOSE 5009 5010

# Запуск при старте контейнера
CMD ["sh", "-c", "python api_server.py & exec python app.py"]
