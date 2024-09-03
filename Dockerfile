# Используем slim образ Python
FROM python:3.11-slim-bullseye

# Установка Poetry и зависимостей
RUN apt-get update && apt-get install -y curl \
    && curl -sSL https://install.python-poetry.org | python3 - \
    && apt-get remove -y curl && apt-get autoremove -y

# Установка рабочей директории на корень проекта
WORKDIR /

# Копирование файлов для установки зависимостей
COPY pyproject.toml poetry.lock ./

# Установка зависимостей через Poetry
RUN /root/.local/bin/poetry install --no-dev

# Установка рабочей директории на директорию приложения
WORKDIR /app

# Копирование приложения
COPY app /app

# Команда запуска
CMD ["/root/.local/bin/poetry", "run", "python", "__main__.py"]