FROM python:3.10-slim

WORKDIR /app

# Update package lists first
RUN apt-get update && apt-get install -y --no-install-recommends \
    wget \
    gnupg \
    # Correct package name is libxrandr2 (not librandr2)
    libxrandr2 \
    # Playwright's install-deps will handle the rest, but we include the core ones for clarity
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libdrm2 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libgbm1 \
    libpango-1.0-0 \
    libcairo2 \
    libasound2 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Use Playwright's built-in command to install Chromium and any missing system dependencies
# This is more robust than manually listing every library
RUN playwright install chromium && playwright install-deps chromium

COPY . .

CMD ["python", "bot.py"]
