FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY ams ./ams
RUN pip install --no-cache-dir '.[s3]' \
    && useradd --uid 10001 --create-home ams \
    && mkdir /archive && chown ams:ams /archive
USER ams
EXPOSE 8000
CMD ["ams-api"]
