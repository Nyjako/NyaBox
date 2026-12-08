# Built on top of the Jellyfin image so the encoder gets the exact same jellyfin-ffmpeg
# (Quick Sync/VAAPI enabled) and the layers are shared with the Jellyfin container.
ARG JELLYFIN_TAG=10.11.11
FROM jellyfin/jellyfin:${JELLYFIN_TAG}

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    FFMPEG=/usr/lib/jellyfin-ffmpeg/ffmpeg \
    FFPROBE=/usr/lib/jellyfin-ffmpeg/ffprobe \
    MEDIACTL_DATA=/srv/nyabox/mediactl

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv util-linux procps smbclient \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/venv

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY mediactl /app/mediactl
WORKDIR /app
ENTRYPOINT []
CMD ["uvicorn", "mediactl.web:app", "--host", "0.0.0.0", "--port", "8000"]
