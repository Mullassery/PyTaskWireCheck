# PyTaskWireCheck is a command-line tool: the image runs it against a project
# mounted at /work.
#
#   docker build -t pytaskwirecheck .
#   docker run --rm -v "$PWD:/work" pytaskwirecheck run
FROM python:3.12-slim

RUN useradd -m -u 1001 appuser
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN pip install --no-cache-dir . && rm -rf /src

USER appuser
WORKDIR /work
ENTRYPOINT ["pytaskwirecheck"]
CMD ["--help"]
