FROM python:3.12-slim
ARG VERSION=dev
LABEL org.opencontainers.image.title="RequestWatch" \
      org.opencontainers.image.description="See who requested what in Seerr and whether anyone watched it"
WORKDIR /app
COPY app.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=5060 DATA_DIR=/app/data APP_VERSION=${VERSION}
VOLUME /app/data
EXPOSE 5060
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:5060/health')" || exit 1
CMD ["python", "/app/app.py"]
