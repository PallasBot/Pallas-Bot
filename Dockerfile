# 基础镜像默认 Docker Hub；国内/弱网拉 registry-1.docker.io 失败时：
#   docker build --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12.15-slim -t pallasbot:local .
#（镜像站域名以当时可用为准；部署说明见 docs/deploy/docker.md）
ARG BASE_IMAGE=python:3.12.15-slim
# 只取与默认 Compose 服务端同一主版本的客户端，避免备份能生成但无法恢复到 PG16。
ARG POSTGRES_CLIENT_IMAGE=postgres:16-trixie
FROM ${POSTGRES_CLIENT_IMAGE} AS postgres-client
FROM ${BASE_IMAGE}

WORKDIR /app

# 默认只使用 Docker CLI 连接显式挂载的宿主机 daemon；不在容器内启动 dockerd
ARG INSTALL_DOCKER_CLI=1
# 可选 Python 包索引；留空时使用 pip / uv 默认索引
ARG UV_DEFAULT_INDEX=

# 合并安装依赖，清理缓存，减少镜像层数
RUN apt-get update && \
    # libatomic1 是 Playwright 自带 Node 的运行库，须在安装 Chromium 之前保留。
    apt-get install -y --no-install-recommends build-essential libatomic1 && \
    if [ "$INSTALL_DOCKER_CLI" = "1" ]; then \
        apt-get install -y --no-install-recommends docker.io; \
    fi && \
    if [ -n "$UV_DEFAULT_INDEX" ]; then \
        pip install --index-url "$UV_DEFAULT_INDEX" --upgrade pip && \
        pip install --index-url "$UV_DEFAULT_INDEX" "uv==0.13.4"; \
    else \
        pip install --upgrade pip && \
        pip install "uv==0.13.4"; \
    fi && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml LICENSE ./
# .dockerignore 排除了 *.md；给 hatchling 提供最小 README 以满足 pyproject readme=
RUN printf '%s\n' '# Pallas-Bot' > README.md

# 默认 extras：perf=jieba-next；pg 为空壳（兼容旧构建参数，PG 驱动已在主依赖）
# 官方扩展不进镜像 extras，运行时用插件商店或 `pallas ext install`
# 部署模板见 deploy/README.md；构建排除见 .dockerignore；编排见 docs/deploy/docker.md
ARG PALLAS_UV_EXTRAS=perf,pg
ARG PALLAS_PACKAGE_VERSION
RUN if [ -n "$PALLAS_PACKAGE_VERSION" ]; then export SETUPTOOLS_SCM_PRETEND_VERSION="${PALLAS_PACKAGE_VERSION#v}"; fi; \
    if [ -n "$UV_DEFAULT_INDEX" ]; then \
        uv pip install --system --default-index "$UV_DEFAULT_INDEX" ".[${PALLAS_UV_EXTRAS}]" --no-cache-dir; \
    else \
        uv pip install --system ".[${PALLAS_UV_EXTRAS}]" --no-cache-dir; \
    fi && \
    apt-get purge -y build-essential && \
    apt-get autoremove -y && \
    rm -rf /root/.cache/pip

# htmlrender 默认会改用自己的存储目录；与 Playwright 指向同一镜像路径，
# 避免被 /app/data 挂载遮挡，也不依赖首次运行时下载。
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pallas-playwright \
    RENDER_STORAGE_PATH=/opt/pallas-playwright
ARG PLAYWRIGHT_DOWNLOAD_HOST
ARG TARGETARCH
RUN if [ "$TARGETARCH" != "arm64" ]; then \
        python -m playwright install --with-deps chromium; \
    else \
        echo "Installing Debian chromium on linux/arm64" && \
        apt-get update && \
        apt-get install -y --no-install-recommends chromium; \
    fi && \
    apt-get install -y --no-install-recommends fonts-noto-cjk git ffmpeg \
        libpq5 libreadline8t64 liblz4-1 libzstd1 zlib1g && \
    rm -rf /var/lib/apt/lists/*

COPY --from=postgres-client /usr/lib/postgresql/16/bin/pg_dump /usr/lib/postgresql/16/bin/pg_restore /usr/lib/postgresql/16/bin/psql /usr/lib/postgresql/16/bin/pg_isready /usr/local/bin/

COPY . .
ARG WEBUI_ZIP_SHA256
RUN if [ -n "$WEBUI_ZIP_SHA256" ]; then echo "$WEBUI_ZIP_SHA256  resource/webui/dist.zip" | sha256sum -c -; fi

# 版本标签和提交 SHA 放在所有 RUN 之后，避免隐式 ARG 使安装层失效。
# CI 传入发版 tag 或 git describe，运行时 /health 的 pallas_bot 优先读此环境变量
ARG PALLAS_BOT_VERSION
ENV PALLAS_BOT_VERSION=${PALLAS_BOT_VERSION}
# CI 传入完整 commit，供无 Git 的容器校验 WebUI Release 兼容性
ARG PALLAS_BOT_COMMIT=
ENV PALLAS_BOT_COMMIT=${PALLAS_BOT_COMMIT}

# `nb run` 默认执行 bot.py。
CMD ["nb", "run"]
