FROM python:3.12-alpine

# PyYAML：面板改写 mihomo 配置前用它做合法性校验，避免写出让 mihomo 无法加载的配置
RUN pip install --no-cache-dir "PyYAML==6.0.2"

COPY server.py index.html login.html /app/

ENV PYTHONUNBUFFERED=1

WORKDIR /app
EXPOSE 9091

CMD ["python", "/app/server.py"]
