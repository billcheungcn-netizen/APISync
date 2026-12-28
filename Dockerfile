FROM python:3.12-alpine
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN addgroup -g 10001 app && adduser -D -H -u 10001 -G app app
COPY requirements.txt ./
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY autosync/ ./autosync/
COPY plugins/ ./plugins/
COPY sync.py web.py config.example.json ./
USER 10001:10001
EXPOSE 8787
CMD ["python3","web.py","--config","/app/data/config.json"]
