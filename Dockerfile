FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY engine.py server.py texts.py ./
COPY web ./web
ENV TZ=Africa/Casablanca DATA_DIR=/data HOST=0.0.0.0 PORT=8080 FCM_SERVICE_ACCOUNT=/data/firebase-service-account.json
EXPOSE 8080
CMD ["python", "server.py", "serve"]
