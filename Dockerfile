FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py engine.py ig.py dashboard.py ./
# Non-root: data akun/session tidak dipegang root di container.
RUN useradd --uid 10001 --no-create-home panel \
    && mkdir -p data && chown -R panel:panel /app/data \
    && chmod 700 /app/data
USER panel
CMD ["python", "bot.py"]
EXPOSE 18081
