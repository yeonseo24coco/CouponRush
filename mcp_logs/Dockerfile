FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY mcp_logs/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# 비밀 가리기 모듈만 공유한다 (agents/common/redact.py)
COPY agents/__init__.py ./agents/__init__.py
COPY agents/common/__init__.py ./agents/common/__init__.py
COPY agents/common/redact.py ./agents/common/redact.py
COPY mcp_logs ./mcp_logs

# 읽기 전용 마운트만 쓰므로 권한을 낮춘다.
USER nobody
CMD ["python", "-m", "mcp_logs.server"]
