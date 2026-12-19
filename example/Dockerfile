FROM python:3.11.11-alpine3.21

RUN adduser -D -H -u 10001 app
WORKDIR /srv
COPY --chown=app:app index.html /srv/index.html

USER 10001
EXPOSE 8080
CMD ["python3", "-m", "http.server", "8080", "--bind", "0.0.0.0", "--directory", "/srv"]
