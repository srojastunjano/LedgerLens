# The program for the server (deploy/compose.yml). The search model is included, so it starts
# without downloading anything.
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml deploy/constraints.txt ./
COPY src ./src
# The constraints keep the versions that were tested: an update never brings others by surprise.
RUN pip install --no-cache-dir -c constraints.txt -e . \
    && python -c "from ledgerlens.embedding import get_embedder; get_embedder()" \
    && chmod -R a+rX data/models && useradd --uid 1000 app && mkdir -p data/raw && chown app data data/raw
COPY deploy/loader.sh ./
USER app
ENV PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1
ENTRYPOINT ["python", "-m", "ledgerlens"]
