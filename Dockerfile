FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Prebuilt FTS index for library 456952 chunks incl. «لمن الملك اليوم» (release v5);
# a Railway FTS_URL variable, if set, overrides this default.
ENV FTS_URL=https://github.com/omursot/telegram-library-bot/releases/download/v5/fts_asset.db
# Compact phrase-DF asset (v113 speed, release v6); downloaded beside
# the FTS index at boot, mmap'd by app/retrieval.py.
ENV PHRASE_HASH_URL=https://github.com/omursot/telegram-library-bot/releases/download/v6/phrase_hash.bin.gz
# glibc arena retention pushed anon to the 512MB cap live
# (2026-12-27 health anon_mb=508); bound arenas + trim eagerly
ENV OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
ENV MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=65536
CMD ["python", "-u", "bot.py"]
