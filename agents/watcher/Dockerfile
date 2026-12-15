FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY agents/requirements.txt ./agents-requirements.txt
RUN pip install --no-cache-dir -r agents-requirements.txt

COPY agents ./agents

# 로그 폴더(./logs)를 마운트하므로 root로 실행한다. 이 컨테이너는 외부로 포트를 열지 않고
# 서버의 127.0.0.1에만 게시된다.
CMD ["python", "-m", "agents.watcher.server"]
