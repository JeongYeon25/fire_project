# 반려식물 관리 서비스 — gunicorn 컨테이너
# 내 PC 개발 환경과 같은 파이썬 버전으로 고정한다.
FROM python:3.14.3-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # 환경변수는 docker-compose의 env_file로만 받는다(마운트한 폴더의 .env를 다시 읽지 않음)
    DJANGO_NO_DOTENV=1 \
    TZ=Asia/Seoul

WORKDIR /usr/src/app

COPY requirements.txt .
RUN pip install -r requirements.txt

# 실행할 때는 docker-compose가 프로젝트 폴더를 이 자리에 마운트한다(.dockerignore로 시크릿·DB는 이미지에 넣지 않음).
COPY . .

EXPOSE 8000

# SQLite라 워커 1개 + 스레드 4개(쓰기 충돌을 줄이고, 메모리 캐시를 한 곳에서 쓰도록). 상담소 응답 대기(최대 20초)를 고려해 timeout 60초.
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "--timeout", "60", "--access-logfile", "-"]
