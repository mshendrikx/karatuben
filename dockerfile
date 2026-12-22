FROM node:22-bookworm-slim AS pot-provider
WORKDIR /opt/bgutil-ytdlp-pot-provider
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git . \
    && cd server && npm ci && npx tsc

FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get upgrade -y

RUN apt-get install -y ffmpeg

# The provider serves PO tokens locally to yt-dlp inside this container.
COPY --from=pot-provider /usr/local/bin/node /usr/local/bin/node
COPY --from=pot-provider /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=pot-provider /opt/bgutil-ytdlp-pot-provider/server /opt/bgutil-ytdlp-pot-provider/server

# Set working directory
WORKDIR /app

# Install dependencies from requirements.txt
COPY requirements.txt .
RUN pip3 install -r requirements.txt

RUN mkdir songs logs downloads

# Copy project files
COPY . .

# Expose port 5001 for web traffic
EXPOSE 5001

# Specify the command to run when the container starts
CMD ["/app/start.sh"]
