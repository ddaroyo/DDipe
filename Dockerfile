FROM python:3.12-alpine

WORKDIR /app

COPY server.py .
COPY public/ ./public/

VOLUME ["/app/data"]
ENV PORT=8088
EXPOSE 8088

CMD ["python", "-u", "server.py"]
