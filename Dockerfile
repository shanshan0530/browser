FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    apache2-utils \
    ca-certificates \
    gettext-base \
    wget \
    fonts-liberation \
    fonts-noto-cjk \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libc6 \
    libcairo2 \
    libcups2 \
    libdbus-1-3 \
    libexpat1 \
    libfontconfig1 \
    libgbm1 \
    libgcc1 \
    libglib2.0-0 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libstdc++6 \
    libx11-6 \
    libx11-xcb1 \
    libxcb1 \
    libxcomposite1 \
    libxcursor1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libxi6 \
    libxrandr2 \
    libxrender1 \
    libxss1 \
    libxtst6 \
    lsb-release \
    nginx \
    novnc \
    websockify \
    x11vnc \
    xdg-utils \
    xvfb \
    && rm -rf /var/lib/apt/lists/*

# 浏览器用的普通用户：不是 root，Chrome 才能开沙盒；也读不到口令文件和旧资料夹。
RUN useradd --system --uid 10001 --user-group --no-create-home \
    --home-dir /data/browser-home --shell /usr/sbin/nologin browser

# 浏览器装在所有用户都能读的地方（默认装在 /root 下，普通用户进不去）。
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN playwright install chromium

COPY main.py .
COPY hands ./hands
COPY nginx.conf /etc/nginx/templates/browser.conf.template
COPY start.sh .
RUN chmod +x start.sh

VOLUME ["/data"]
EXPOSE 8080

CMD ["./start.sh"]
