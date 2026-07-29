# BTC 自动交易系统 Docker 镜像
FROM python:3.12-slim

WORKDIR /app

# 安装依赖
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制源代码
COPY src/ ./src/
COPY run.py .

# 创建必要目录
RUN mkdir -p logs data

# 以非root用户运行
RUN useradd -m trader && chown -R trader:trader /app
USER trader

# 健康检查
HEALTHCHECK --interval=60s --timeout=10s --retries=3 \
    CMD python -c "import sys; sys.path.insert(0,'/app'); from src.main import *; print('OK')" || exit 1

CMD ["python", "run.py"]
