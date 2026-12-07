# The published image digest pins the complete installed package closure.
FROM cgr.dev/chainguard/wolfi-base@sha256:cc7d4006ee760d035bbfb8475cabbed324d2ee400bfce8972742a318608d31fd AS runtime

USER root
RUN apk add --no-cache \
      libxml2 python-3.12 python-3.12-base glib mesa-gl mesa-libgallium \
      cmake bash libmagic=5.48-r5 wget git openjpeg \
      poppler=26.12.0-r0 poppler-utils=26.12.0-r0 poppler-glib=26.12.0-r0 \
      libreoffice-26.8=26.8.3.1-r0 tesseract=5.5.2-r8 font-ubuntu=1.001-r2 fontconfig=2.18.4-r0 && \
    ln -sf /usr/bin/python3.12 /usr/bin/python3 && \
    ln -sf /usr/bin/python3.12 /usr/bin/python && \
    ln -sf /usr/lib/libreoffice/program/soffice.bin /usr/bin/libreoffice && \
    ln -sf /usr/lib/libreoffice/program/soffice.bin /usr/bin/soffice && \
    chmod +x /usr/lib/libreoffice/program/soffice.bin && fc-cache -fv

ARG TESSDATA_COMMIT=ced78752cc61322fb554c280d13360b35b8684e4
ARG TESSCONFIGS_COMMIT=3decf1c8252ba6dbeef0bf908f4b0aab7f18d113
RUN git init /tmp/tessdata && \
    git -C /tmp/tessdata remote add origin https://github.com/tesseract-ocr/tessdata.git && \
    git -C /tmp/tessdata fetch --depth 1 origin ${TESSDATA_COMMIT} && \
    git -C /tmp/tessdata checkout FETCH_HEAD && \
    mkdir -p /usr/local/share/tessdata && \
    cp /tmp/tessdata/*.traineddata /usr/local/share/tessdata && \
    git init /tmp/tessconfigs && \
    git -C /tmp/tessconfigs remote add origin https://github.com/tesseract-ocr/tessconfigs.git && \
    git -C /tmp/tessconfigs fetch --depth 1 origin ${TESSCONFIGS_COMMIT} && \
    git -C /tmp/tessconfigs checkout FETCH_HEAD && \
    cp -r /tmp/tessconfigs/configs /tmp/tessconfigs/tessconfigs /usr/local/share/tessdata/ && \
    rm -rf /tmp/tessdata /tmp/tessconfigs

# Keep the Python tool available to both the product and CI.
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /uvx /usr/local/bin/
RUN rm -rf /usr/lib/python3.10 /usr/lib/python3.11 /usr/lib/python3.13 && \
    rm -f /usr/bin/python3.13 && \
    mkdir -p /usr/share/unstructured && \
    apk info -v | sort > /usr/share/unstructured/system-packages.txt
ENV TESSDATA_PREFIX=/usr/local/share/tessdata
ENV UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# CI inherits the exact runtime layer and adds only test orchestration tools.
FROM runtime AS ci
RUN apk add --no-cache --no-upgrade make coreutils curl jq diffutils findutils gzip grep gawk sed \
      docker-cli docker-compose gnutar zstd

# Wolfi does not package diffstat, used by the fixture comparison scripts.
RUN apk add --no-cache --no-upgrade --virtual .diffstat-build gcc glibc-dev && \
    wget -q -O /tmp/diffstat.tgz https://invisible-island.net/archives/diffstat/diffstat-1.68.tgz && \
    echo '89f9294a8ac74fcef6f1b9ac408f43ebedf8d208e3efe0b99b4acc16dc6582c7  /tmp/diffstat.tgz' | sha256sum -c - && \
    tar -xzf /tmp/diffstat.tgz -C /tmp && \
    cd /tmp/diffstat-1.68 && ./configure && make && make install && \
    rm -rf /tmp/diffstat* && apk del .diffstat-build

# Fail publication if CI tool dependencies replace or remove any runtime package.
RUN apk info -v | sort > /tmp/ci-packages.txt && \
    comm -23 /usr/share/unstructured/system-packages.txt /tmp/ci-packages.txt > /tmp/runtime-drift.txt && \
    cat /tmp/runtime-drift.txt && test ! -s /tmp/runtime-drift.txt && \
    rm /tmp/ci-packages.txt /tmp/runtime-drift.txt
ENV DO_NOT_TRACK=1
