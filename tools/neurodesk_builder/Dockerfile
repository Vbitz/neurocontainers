FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8
RUN apt-get update -qq \
    && apt-get install -y -q --no-install-recommends \
        ca-certificates \
        git \
        python3 \
        python3-pip \
    && pip3 install --no-cache-dir --break-system-packages \
        "attrs>=23.0.0" \
        "jinja2>=3.1.6" \
        "jsonschema>=4.23.0" \
        "packaging>=24.2" \
        "pyyaml>=6.0.2" \
        "requests>=2.32.0" \
        "rich>=13.0.0" \
        "urllib3>=1.26" 2>/dev/null || \
       pip3 install --no-cache-dir \
        "attrs>=23.0.0" \
        "jinja2>=3.1.6" \
        "jsonschema>=4.23.0" \
        "packaging>=24.2" \
        "pyyaml>=6.0.2" \
        "requests>=2.32.0" \
        "rich>=13.0.0" \
        "urllib3>=1.26" \
    && apt-get purge -y -q python3-pip \
    && apt-get autoremove -y -q \
    && rm -rf /var/lib/apt/lists/* /root/.cache /usr/share/doc/* /usr/share/man/*
COPY app.py /opt/neurodesk-builder/app.py
RUN chmod 755 /opt/neurodesk-builder/app.py
WORKDIR /work
ENTRYPOINT ["/usr/bin/python3", "/opt/neurodesk-builder/app.py"]
