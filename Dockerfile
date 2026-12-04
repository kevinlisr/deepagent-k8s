# K8sOps Agent 生产镜像。
# 使用 slim 基础镜像，安装 Python 依赖后以非 root 用户运行。
FROM python:3.12-slim

# 不生成 .pyc；日志实时输出；不缓存 pip 包以减小镜像体积
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 安装 HTTPS 证书，便于访问 Kubernetes API 和模型 API
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 先复制依赖文件，利用 Docker 层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码与内置 Skills
COPY app ./app
COPY skills ./skills

# 以非 root 用户运行；data 目录用于 SQLite/产物
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# 容器健康检查：访问 FastAPI 健康接口
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health').read()"

# 生产启动命令（单进程，checkpoint 使用 SQLite/PostgreSQL）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
