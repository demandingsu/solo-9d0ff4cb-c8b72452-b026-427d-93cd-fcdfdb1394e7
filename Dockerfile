FROM python:3.11-slim

WORKDIR /app

# 仅标准库，无第三方依赖
COPY run.py ./
COPY app ./app
COPY samples ./samples

RUN mkdir -p /data \
    && useradd -r -u 10001 appuser \
    && chown -R appuser:appuser /data /app

USER appuser

ENV APP_DATA_DIR=/data \
    PORT=8000 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

# -I 隔离模式：忽略环境变量与用户站点包，避免被植入模块影响
CMD ["python3", "-I", "run.py"]
