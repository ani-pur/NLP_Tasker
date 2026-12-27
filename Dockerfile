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

# 4 workers * 50 threads = 200 requests at a time. Workers are for computing (one per core of the laptop it runs on),
# threads for waiting: adding a task holds one for the second or so the LLM takes. Load tested on that laptop: with
# more threads, page loads get slower; with more workers, nothing gets faster.
CMD ["gunicorn", "-b", "0.0.0.0:5000", "-w", "4", "--threads", "50", "--worker-class", "gthread", "logic.main:app"]
