# Use official Python image
FROM python:3.13-slim

# Set working directory in container
WORKDIR /localtodo

# Copy project files into the container
COPY requirements.txt .

# Install dependencies from requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Give the user a real home so gunicorn's control socket has somewhere to live
# (without one it logs a permission error on /nonexistent at every boot).
RUN adduser --system --home /home/appuser appuser && chown appuser /localtodo

# --chown here instead of a chown -R afterwards, which would store every file in the image twice
COPY --chown=appuser:nogroup . .

USER appuser
ENV HOME=/home/appuser

# Expose Flask's default port
EXPOSE 5000

# 8 workers * 25 threads = 200 requests at a time. Workers are for computing (one per CPU thread of the laptop it runs
# on), threads for waiting: adding a task holds one for the second or so the LLM takes. Load tested on that laptop: 8
# workers answer about 20% more than 4, and the number of threads makes no difference.
# WEB_CONCURRENCY is the number of workers, for gunicorn and for logic/llm_vendors.py.
ENV WEB_CONCURRENCY=8
CMD ["gunicorn", "-b", "0.0.0.0:5000", "--threads", "25", "--worker-class", "gthread", "logic.main:app"]
