FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Prebuilt FTS index for library 456952 chunks incl. «لمن الملك اليوم» (release v5);
# a Railway FTS_URL variable, if set, overrides this default.
ENV FTS_URL=https://github.com/omursot/telegram-library-bot/releases/download/v5/fts_asset.db
CMD ["python", "-u", "bot.py"]
